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
5. Open the page on a phone, run the attack, approve a payment, copy the Python
   snippet and run it, then open a waiting payment on its own page.

Keep it to one instance and one worker: sandboxes live in memory, so a restart or a
new deploy clears them. It holds 400 visitors' sandboxes at once in 512 MB, and drops
the least recently used when full.
