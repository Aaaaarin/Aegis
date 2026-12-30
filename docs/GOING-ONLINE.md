# Putting the demo online

Only `backend/public_app.py` goes online. It has no accounts, no database and
nothing that visitors share.

1. Create one **Web Service** on Render from this repository. Set the branch to the one
   this file is on, the language to **Docker** and the Dockerfile path to
   `./Dockerfile.demo`. Don't use the Blueprint option: `render.yaml` also describes the
   operator console, whose sign-ins are published in this repository, and a Blueprint
   would put both online.
2. Pick a plan that doesn't sleep. The free one sleeps after 15 minutes without
   visitors and takes about a minute to wake, which loses people who tap a link.
   The smallest paid one was listed at $7 a month on 29 December 2026.
3. Set `AEGIS_TRUST_PROXY=1` and `AEGIS_CONTACT_URL` to the page where people should
   reach you.
4. Optional, for real test receipts: create a RazorpayX account, switch to test mode,
   generate a key, add test balance, and set `RAZORPAY_KEY_ID` (starts `rzp_test_`),
   `RAZORPAY_KEY_SECRET` and `RAZORPAYX_ACCOUNT_NUMBER` on Render. Test mode needs no
   KYC and no IP allowlist. Without these the page says payments are pretend.
5. Optional, for a real AI agent: see below. Without a key the page says that its agent
   is scripted.
6. Open the page on a phone, run the attack, approve a payment, copy the Python
   snippet and run it, then open a waiting payment on its own page.

Keep it to one instance and one worker: sandboxes live in memory, so a restart or a
new deploy clears them. It holds 400 visitors' sandboxes at once in 512 MB, and drops
the least recently used when full.

## The real AI agent

It's off until the server has an OpenAI key. You can host the page first and add the key
later. To turn it on:

1. In the [OpenAI platform](https://platform.openai.com/), make a project just for this
   page. In its project settings, open Limits, choose Edit spend limit, set a small monthly
   amount and turn on "Enforce a hard limit". Leave auto recharge off when you add credit.
2. Create an API key in that project.
3. On Render, under Environment, add these and deploy:

| Name | Value |
|---|---|
| `OPENAI_API_KEY` | the key. Type it only there, never in a file or a chat |
| `AEGIS_AI_DAILY_USD` | the most it may spend in a day, in dollars. `1` if you leave it out |
| `AEGIS_AI_MODEL` | leave it out for `gpt-6-luna`, or `gpt-6.2-sol` |

The service's log then has a line like `AI agent: on, GPT-6 Luna, at most $1.00 a day.`
If it says `off`, `refused (401)` or `no credit left`, that is what to fix.

**Why GPT-6 Luna.** OpenAI recommends it for high-volume work where cost matters, and it's
their cheapest current model on the price list. GPT-6.2 Sol is stronger, at 20 times the price.

**What it costs.** One try is about 1,000 tokens in and 100 to 400 out. At
[OpenAI's listed prices](https://developers.openai.com/api/docs/pricing) on 29 December 2026
($0.10 in and $0.50 out per million), that's roughly $0.0003, so $1 covers about 3,000 tries.
That is worked out from the length of the text, not measured on a bill. One try can't pass
$0.003.

**What keeps it inside the limit.** The most a call could cost is set aside before it's
made, so a crowd at the same moment can't pass the limit. One address gets a fifth of the
day. The count starts again at midnight UTC, and also when the server restarts, which is why
the hard limit in step 1 matters. OpenAI says its own limit can be passed by a little.

**When it can't answer** (no credit, a wrong key, the limit reached, more than 12 seconds),
the scripted agent reads the document and the page says so. After a refused key it waits
10 minutes before it tries again, or you can redeploy.

What a visitor writes under "A real AI" is sent to OpenAI, and the page tells them. The
server asks OpenAI not to store the answers. Your key stays on the server: it's never in the
page, an error or the log.
