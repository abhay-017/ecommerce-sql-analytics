"""
Export the cleaned SQLite model (built by run_analysis.py) into CSV tables for the
Power BI dashboard (powerbi/Ecommerce_Dashboard.pbip / .pbix).

All business logic stays in SQL and follows the same rules as sql/01-05:
  - clean sales only (no cancellations, returns, zero prices or non-product codes)
  - returns kept separately so revenue can be reported net of returns
  - RFM scores / segments and cohort definitions identical to sql/03 and sql/04

Usage (from the project root, after run_analysis.py):
    python powerbi/export_powerbi_data.py
"""
import sqlite3
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DB_FILE = ROOT / "retail.db"
OUT_DIR = Path(__file__).resolve().parent / "data"

QUERIES = {
    # ---------------------------------------------------------------- fact: one row per order
    "fact_orders": """
        WITH first_month AS (
            SELECT customer_id, STRFTIME('%Y-%m', first_order_day) AS cohort_month FROM customers
        )
        SELECT o.invoice,
               CAST(o.customer_id AS INTEGER)                        AS customer_id,
               o.country,
               o.order_day                                           AS order_date,
               CAST(STRFTIME('%H', o.order_ts) AS INTEGER)           AS order_hour,
               o.line_items,
               o.units,
               o.order_value,
               CASE WHEN o.customer_id IS NULL          THEN 'Guest'
                    WHEN o.order_month = f.cohort_month THEN 'New'
                    ELSE 'Returning' END                             AS customer_type
        FROM orders o
        LEFT JOIN first_month f ON f.customer_id = o.customer_id
        ORDER BY o.order_ts
    """,
    # ---------------------------------------------------------------- fact: one row per returned line
    "fact_returns": """
        SELECT invoice,
               stock_code,
               return_day                       AS return_date,
               units_returned,
               value_returned,
               CAST(customer_id AS INTEGER)     AS customer_id,
               country
        FROM returns
    """,
    # ---------------------------------------------------------------- dim: customers with RFM segment
    "dim_customers": """
        WITH ref AS (SELECT DATE(MAX(order_day), '+1 day') AS ref_day FROM orders),
        rfm AS (
            SELECT c.*,
                   CAST(JULIANDAY(ref.ref_day) - JULIANDAY(c.last_order_day) AS INTEGER) AS recency_days
            FROM customers c CROSS JOIN ref
        ),
        scored AS (
            SELECT *,
                   NTILE(5)  OVER (ORDER BY recency_days DESC) AS r_score,
                   NTILE(5)  OVER (ORDER BY total_orders ASC)  AS f_score,
                   NTILE(5)  OVER (ORDER BY total_revenue ASC) AS m_score,
                   NTILE(10) OVER (ORDER BY total_revenue DESC) AS revenue_decile
            FROM rfm
        )
        SELECT CAST(customer_id AS INTEGER)                         AS customer_id,
               home_country,
               first_order_day                                      AS first_order_date,
               last_order_day                                       AS last_order_date,
               STRFTIME('%Y-%m-01', first_order_day)                AS cohort_month,
               total_orders,
               total_revenue,
               recency_days,
               r_score, f_score, m_score,
               CASE
                   WHEN r_score >= 4 AND f_score >= 4 THEN 'Champions'
                   WHEN r_score >= 3 AND f_score >= 3 THEN 'Loyal Customers'
                   WHEN r_score >= 4 AND f_score <= 2 THEN 'New / Promising'
                   WHEN r_score <= 2 AND f_score >= 3 THEN 'At Risk'
                   WHEN r_score = 3  AND f_score <= 2 THEN 'Need Attention'
                   ELSE 'Hibernating / Lost'
               END                                                  AS rfm_segment,
               CASE WHEN total_orders = 1   THEN '1 order'
                    WHEN total_orders <= 3  THEN '2-3 orders'
                    WHEN total_orders <= 10 THEN '4-10 orders'
                    ELSE '11+ orders' END                           AS order_bucket,
               CASE WHEN total_orders = 1   THEN 1
                    WHEN total_orders <= 3  THEN 2
                    WHEN total_orders <= 10 THEN 3
                    ELSE 4 END                                      AS order_bucket_sort,
               revenue_decile
        FROM scored
    """,
    # ---------------------------------------------------------------- dim: products with gross / net / Pareto class
    "dim_products": """
        WITH totals AS (
            SELECT SUM(net_revenue) AS total_net, COUNT(*) AS n_positive
            FROM products WHERE net_revenue > 0
        ),
        ranked AS (
            SELECT p.stock_code,
                   COALESCE(p.description, p.stock_code)             AS description,
                   p.orders, p.units_sold, p.avg_price,
                   p.revenue                                         AS gross_revenue,
                   p.units_returned,
                   ROUND(p.revenue - p.net_revenue, 2)               AS value_returned,
                   p.net_revenue,
                   ROUND(100.0 * MIN(p.units_returned, p.units_sold) / p.units_sold, 1) AS return_rate_pct,
                   ROW_NUMBER() OVER (ORDER BY p.net_revenue DESC)   AS net_rank,
                   ROW_NUMBER() OVER (ORDER BY p.revenue DESC)       AS gross_rank,
                   CASE WHEN p.units_sold >= 1000 THEN
                        ROW_NUMBER() OVER (PARTITION BY p.units_sold >= 1000
                                           ORDER BY 1.0 * MIN(p.units_returned, p.units_sold) / p.units_sold DESC,
                                                    p.units_sold DESC) END AS return_rank,
                   SUM(MAX(p.net_revenue, 0)) OVER (ORDER BY p.net_revenue DESC
                       ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) / t.total_net AS cum_share,
                   t.total_net, t.n_positive
            FROM products p CROSS JOIN totals t
        )
        SELECT stock_code, description, orders, units_sold, avg_price, gross_revenue,
               units_returned, value_returned, net_revenue, return_rate_pct,
               net_rank, gross_rank, return_rank,
               ROUND(100.0 * cum_share, 2)                          AS cum_pct_net_revenue,
               CASE WHEN net_revenue > 0
                    THEN ROUND(100.0 * net_rank / n_positive, 2) END AS pct_of_catalogue,
               -- a product belongs to a class if the revenue *before* it is still below the threshold
               CASE WHEN net_revenue <= 0                                   THEN 'D - No net revenue'
                    WHEN cum_share - net_revenue / total_net < 0.80         THEN 'A - Top 80% of revenue'
                    WHEN cum_share - net_revenue / total_net < 0.95         THEN 'B - Next 15%'
                    ELSE 'C - Long tail (last 5%)' END              AS pareto_class
        FROM ranked
    """,
    # ---------------------------------------------------------------- cohort retention (long format)
    "fact_cohort_retention": """
        WITH cohort AS (
            SELECT customer_id,
                   STRFTIME('%Y-%m-01', first_order_day) AS cohort_month,
                   CAST(STRFTIME('%Y', first_order_day) AS INTEGER) * 12
                     + CAST(STRFTIME('%m', first_order_day) AS INTEGER) AS cohort_index
            FROM customers
        ),
        cohort_size AS (
            SELECT cohort_month, MIN(cohort_index) AS cohort_index, COUNT(*) AS cohort_size
            FROM cohort GROUP BY cohort_month
        ),
        activity AS (
            SELECT DISTINCT o.customer_id, c.cohort_month,
                   CAST(STRFTIME('%Y', o.order_day) AS INTEGER) * 12
                     + CAST(STRFTIME('%m', o.order_day) AS INTEGER) - c.cohort_index AS month_number
            FROM orders o JOIN cohort c ON c.customer_id = o.customer_id
            WHERE o.order_month < '2011-12'                     -- Dec 2011 is a partial month
        ),
        seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 12)   -- months 1-12, as in sql/04
        SELECT s.cohort_month,
               s.cohort_size,
               seq.n                                                AS month_number,
               COUNT(a.customer_id)                                 AS active_customers
        FROM cohort_size s
        CROSS JOIN seq
        LEFT JOIN activity a ON a.cohort_month = s.cohort_month AND a.month_number = seq.n
        WHERE s.cohort_index + seq.n <= 2011 * 12 + 11            -- observable up to Nov 2011
        GROUP BY s.cohort_month, s.cohort_size, seq.n
        ORDER BY s.cohort_month, seq.n
    """,
    # ---------------------------------------------------------------- dim: countries / market
    "dim_country": """
        SELECT country,
               CASE WHEN country = 'United Kingdom' THEN 'United Kingdom' ELSE 'International' END AS market
        FROM (SELECT country FROM orders UNION SELECT country FROM returns)
        WHERE country IS NOT NULL
    """,
}


def main() -> None:
    OUT_DIR.mkdir(exist_ok=True)
    with sqlite3.connect(DB_FILE) as con:
        for name, sql in QUERIES.items():
            df = pd.read_sql_query(sql, con)
            if "customer_id" in df:   # guest orders have no ID: keep the column integer, not float
                df["customer_id"] = df["customer_id"].astype("Int64")
            if name == "fact_cohort_retention":   # readable labels for the heatmap
                df["cohort_label"] = pd.to_datetime(df["cohort_month"]).dt.strftime("%b %Y")
                df["month_label"] = "M" + df["month_number"].astype(str)
            if name == "dim_products":
                df["return_rank"] = df["return_rank"].astype("Int64")
                # Power BI compares text case-insensitively, so 85123A / 85123a (same description) would be
                # merged into one bar. Keep the description for the biggest variant, tag the others with their rank.
                key = df["description"].str.upper()
                first = df.groupby(key)["net_rank"].transform("min") == df["net_rank"]
                df["product_label"] = df["description"].where(
                    first, df["description"] + " (#" + df["net_rank"].astype(str) + ")")
            df.to_csv(OUT_DIR / f"{name}.csv", index=False)
            print(f"  {name:<24} {len(df):>7,} rows")
    # product pairs come straight from the SQL basket analysis (sql/05)
    pairs = pd.read_csv(ROOT / "results" / "20_bought_together.csv")
    pairs.to_csv(OUT_DIR / "fact_bought_together.csv", index=False)
    print(f"  {'fact_bought_together':<24} {len(pairs):>7,} rows")


if __name__ == "__main__":
    main()
