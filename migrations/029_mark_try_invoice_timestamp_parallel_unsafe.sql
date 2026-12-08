-- stg.try_invoice_timestamp uses a PL/pgSQL EXCEPTION block (subtransaction),
-- which PostgreSQL forbids inside parallel worker processes.
alter function stg.try_invoice_timestamp(text) parallel unsafe;
