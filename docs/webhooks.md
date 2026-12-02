# Webhooks on a server install

Routines don't need webhooks. Ringkeeper checks each client's accounts every 2 minutes
by itself, on the desktop app and on a server. A webhook only makes a routine hear about
something sooner, and it works only on a server install that the service can reach.
The desktop app never opens a door to the internet.

Two kinds of address take calls, both under `/hooks/` on the server's API:

- **A routine's own webhook** (`/hooks/<routine>/<secret>`): a routine set to run
  when its address is called. Its page shows the address. Anyone with the address can
  start it, so keep it private.
- **Signed events from a service** (`/hooks/stripe/<connection>/events`): Stripe sends
  each event, signed with the secret you paste into the connection. A routine page shows
  the address. Unsigned calls get "not found". See [Stripe events](services/stripe-events.md).

## The easiest free way: a Cloudflare Tunnel

A Cloudflare Tunnel lets services reach `/hooks/` without opening a port on your
server or router. It's free with a Cloudflare account and a domain on Cloudflare. Send
only `/hooks/` through it, never the rest of the API:

1. Install `cloudflared` on the server (Cloudflare's docs have a package for each system).
2. Sign in and make a tunnel:

   ```sh
   cloudflared tunnel login
   cloudflared tunnel create ringkeeper-hooks
   cloudflared tunnel route dns ringkeeper-hooks hooks.example.com
   ```

3. Put this in `~/.cloudflared/config.yml`, with your tunnel's ID and the port the API
   listens on (8000 with the included `docker-compose.yml`):

   ```yaml
   tunnel: <tunnel ID>
   credentials-file: /home/<you>/.cloudflared/<tunnel ID>.json
   ingress:
     - hostname: hooks.example.com
       path: ^/hooks/
       service: http://localhost:8000
     - service: http_status:404
   ```

4. Run it: `cloudflared tunnel run ringkeeper-hooks` (or install it as a service with
   `cloudflared service install`).

Then give the service `https://hooks.example.com` followed by the address the routine page
shows, for example `https://hooks.example.com/hooks/stripe/<connection>/events`.

A quick tunnel (`cloudflared tunnel --url ...`) changes its address every time it starts
and sends everything through, not just `/hooks/`, so don't use one for this.

## Other ways

Any reverse proxy you already run (Caddy, nginx, Traefik) works the same way: send
`/hooks/` to the API's port, over HTTPS, and nothing else.
