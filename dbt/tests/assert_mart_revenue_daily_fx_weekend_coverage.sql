-- When GBP->USD FX rates exist at or before event_date, mart_revenue_daily
-- must resolve a positive rate with fx_rate_date <= event_date (weekend/holiday
-- transactions fall back to the latest prior rate).
select
    mart.source_file_id,
    mart.event_date,
    mart.fx_rate_gbp_usd,
    mart.fx_rate_date
from {{ ref('mart_revenue_daily') }} as mart
where exists (
    select 1
    from {{ ref('stg_fx_rate_daily') }} as fx
    where fx.base_currency = 'GBP'
      and fx.quote_currency = 'USD'
      and fx.rate_date <= mart.event_date
)
  and (
      mart.fx_rate_gbp_usd is null
      or mart.fx_rate_gbp_usd <= 0
      or mart.fx_rate_date is null
      or mart.fx_rate_date > mart.event_date
  )
