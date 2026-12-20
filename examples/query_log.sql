-- A sample of query history, as exported from a warehouse's query log.
-- The maintenance pipeline mines it for joins that people use in practice.

SELECT c.region, SUM(o.amount_cents) FROM orders o JOIN customers c ON o.customer_id = c.customer_id GROUP BY 1;
SELECT o.order_id, r.reason FROM refunds r JOIN orders o ON r.order_id = o.order_id WHERE r.amount_cents > 5000;
SELECT o.region, COUNT(*) FROM orders o JOIN refunds r ON r.order_id = o.order_id GROUP BY o.region;
SELECT r.refund_id, o.order_date FROM refunds r LEFT JOIN orders o ON o.order_id = r.order_id;
-- A join that is popular but wrong: it matches order ids against customer ids.
SELECT c.name, o.amount_cents FROM orders o JOIN customers c ON o.order_id = c.customer_id;
SELECT c.name, COUNT(*) FROM orders o JOIN customers c ON o.order_id = c.customer_id GROUP BY c.name;
SELECT c.segment, SUM(o.amount_cents) FROM orders o JOIN customers c ON o.order_id = c.customer_id GROUP BY 1;
