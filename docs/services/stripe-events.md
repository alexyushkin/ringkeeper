# Stripe events

For routines that start when something happens in a client's Stripe account: an invoice is
paid, a payment fails, a new customer signs up. To work in Stripe itself (look things up,
make a payment link), add **Stripe** from the catalog and sign in; that's a separate
connection.

## Where to get the key

In Stripe, open **Developers**, then **API keys**, and choose
[**Create restricted key**](https://dashboard.stripe.com/apikeys/create). Name it
Ringkeeper, set **Events** to **Read** and leave everything else as **None**. Copy the key
(it starts `rk_live_` or `rk_test_`) into the connection in Ringkeeper.

A key made in a sandbox or test mode reaches test data only. A secret key (`sk_`) isn't
taken: it could do much more than read events.

## What it can do

- **Read:** the account's events, and one event at a time. Nothing else.
- **Change:** nothing. The key can't, and the connection has no operation that would.

## Routines

Choose **When something happens**, then **Something happens in Stripe**, and this
connection. Stripe is checked every 2 minutes. Each new event starts one run, with
`{{event.what}}` ("An invoice was paid: 125 USD, anna@northwind.example."),
`{{event.event_type}}`, `{{event.amount}}`, `{{event.currency}}`, `{{event.customer}}` and
`{{event.link}}` (the event in Stripe).

**Which events** takes Stripe's names: `invoice.paid`, or `charge.*` for every charge event,
separated by commas. Leave it empty for every event. A routine can also filter on the
amount (**amount over**) and the customer's email (**sender**).

Stripe keeps events for 30 days. If Ringkeeper was off longer, events from before then are
gone; it carries on from what's there.

## Webhooks (server installs)

Polling needs nothing from Stripe. A server that Stripe can reach can also be sent each
event as it happens:

1. In Stripe, open **Developers**, then **Webhooks**, and add an endpoint:
   `https://<your server>/hooks/stripe/<connection ID>/events`, with the events you want.
2. Copy its **signing secret** (`whsec_...`) into the connection's **Webhook signing secret**.

Every call is checked against that secret and must be under five minutes old; anything else
gets "not found". An event that arrives by webhook and is also found by the next check runs
a routine once. The desktop app isn't reachable from the internet, so it only polls. To
reach a server, see [Webhooks on a server install](../webhooks.md) (a Cloudflare Tunnel is
the easiest free way).
