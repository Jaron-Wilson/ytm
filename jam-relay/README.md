# jam-relay

Cloudflare Worker with two SQLite-backed Durable Objects. It relays small JSON
messages for a ytm "Jam": now playing, queue, members, join requests, add-song,
skip votes, and search requests and results. No audio, no accounts, no secrets,
no YouTube API key. Searches are forwarded to the host's ytm, which answers.

## Files

- `wrangler.toml` placeholders only (name, bindings, vars, commented custom domain route)
- `src/worker.js` routing, room creation, per-IP `Limiter` Durable Object, serves the guest page
- `src/room.js` the `Room` Durable Object (hibernation API, storage backed state, expiry alarm)
- `src/page.js` the guest HTML page as a string, plus its pure clock and drift functions
- `test/relay.test.mjs` integration tests (starts `wrangler dev --local` itself)

## Run

    npm install
    npm run dev      # local only, wrangler dev --local
    npm test         # node --test, needs Node 22 and no network or Cloudflare account

The tests start and stop their own local wrangler, one process at a time. They
never log in and never deploy. Set `WRANGLER_SEND_METRICS=false` to keep wrangler quiet.

## Config vars

`JAM_IDLE_HOURS` (4), `JAM_HOST_GRACE_MINUTES` (15), `JAM_ALARM_SECONDS` (600),
`JAM_MEMBER_GRACE_SECONDS` (120). The tests override them with `--var`.

## Deploy

Edit `wrangler.toml` (optionally enable the custom domain route) and run
`npx wrangler deploy` from this folder. The first deploy applies the `v1` migration.
