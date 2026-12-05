# NumberHub

NumberHub supports the 5SIM and SMSPool number catalogues, wallet-funded purchases,
order history, and provider SMS status checks. SMS messages are shown only when
returned by the provider. Paystack deposits are verified server-side before the
wallet ledger is credited. Referrals and existing account history are retained.

## Configuration

- `SECRET_KEY`: a long, private application secret.
- `DATABASE_PATH` or `DATABASE_URL`: SQLite path or PostgreSQL connection URL.
- `FIVE_SIM_API_KEY`: API key for 5SIM.
- `SMSPOOL_API_KEY`: API key for SMSPool.
- `USD_TO_NGN_RATE`: fallback USD/NGN conversion rate (default `1500`).
- `FIVE_SIM_MARKUP_PERCENT`: 5SIM customer markup percentage (default `30`).
- `SMSPOOL_USD_TO_NGN_RATE`: optional SMSPool-specific conversion rate; defaults
  to `USD_TO_NGN_RATE`.
- `SMSPOOL_MARKUP_PERCENT`: SMSPool customer markup percentage applied after
  USD-to-NGN conversion (default `30`); independent of the 5SIM markup setting.
- `PAYSTACK_SECRET_KEY`: Paystack secret key for wallet deposits.
- `PAYSTACK_CURRENCY`: Paystack transaction currency (default `NGN`).
- `WALLET_MIN_DEPOSIT_KOBO` and `WALLET_MAX_DEPOSIT_KOBO`: allowed deposit bounds.
- `PUBLIC_BASE_URL`: public HTTPS origin used for payment callbacks and referral links.

Set secrets in Render's environment settings, not in source control. `.env.example`
contains placeholders only.

## Purchases

Both provider catalogues show live prices. Before a purchase, NumberHub rechecks
the selected provider price, reserves the wallet amount in the ledger, and sends
an idempotent one-number order. Definitive provider rejections are refunded to
the wallet; uncertain results keep funds reserved for reconciliation to prevent
duplicate orders. An SMSPool order later reported as refunded by SMSPool is
credited back to the wallet once. Pending SMSPool orders can be cancelled from
the order page; the wallet is refunded only after SMSPool confirms cancellation.

Purchasing submits a real order and can spend the provider account balance.
Do not submit a purchase unless the customer and provider account are intended
to place it.
