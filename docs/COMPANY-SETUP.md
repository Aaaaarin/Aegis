# Setting up Aegis for your company

At the end of this page, one of your agents can only pay people you listed, for bills
you're expecting, and anything odd waits for a person. Your own code still makes the
payments and keeps the payment key. Aegis never sees it, and neither should the agent.
(In the public demo, Aegis holds the key to a pretend bank so that visitors have
something to attack.)

You need Python 3.10 or newer on one machine that stays on.

## 1. Start it

```bash
git clone -b linkedin-demo https://github.com/Aaaaarin/Aegis aegis && cd aegis
python3 -m venv .venv
.venv/bin/pip install -r requirements-demo.txt
AEGIS_DATA=./aegis-data .venv/bin/python -m uvicorn company_app:app --app-dir backend --port 8000
```

Everything is in this one folder. Your records are in `aegis-data`.

It prints an address that works once. Open it, and make the owner's account.

## 2. Tell it what's allowed

On the page:

1. **Add an agent.** Name it and choose what it pays. Its key is shown once, so copy it.
2. **Add the people it may pay**, with their account numbers and a monthly limit. You can
   paste a list from a spreadsheet.
3. **Add the bills you're expecting.** A bill that isn't there, or has another amount,
   waits for a person. Your accounting software can add them for you, see below.
4. **Check the limits**, above all the line where a person decides.

## 3. Put it in front of your payment code

```bash
curl -O http://127.0.0.1:8000/aegis_guard.py
```

```python
from aegis_guard import Aegis, Refused, Waiting

aegis = Aegis("http://127.0.0.1:8000", key="the key you copied")

@aegis.guard("payment.initiate")
def pay(payee, amount, reference, account=None):
    # Your payment code. Pay `account`: it is the one on file, not the agent's.
    return "your bank's id for the payment"

try:
    pay("Acme Supplies", 18500, "AC-14")
except Waiting as later:
    print("A person has to decide:", later)
except Refused as no:
    print("Not paid:", no)
```

Use `refund.issue` for a refunds agent and `payroll.pay` for a payroll agent.

Then take the payment key away from the agent itself. If the agent can read the key, it
can pay without asking. Keep the key with this code, in a process the agent can only
call. The agent can be any model, or none: Aegis never asks one, and needs no AI key.
For an agent that speaks MCP, `aegis_mcp.py` is that process: give it
`AEGIS_PAY_COMMAND`, your own program that makes one payment.

Try three calls before you trust it: a bill you listed, the same one again, and one from
a vendor who isn't on the list. Only the first should reach your code.

## 4. Add people

An **owner** can do everything. An **approver** answers payments and can stop agents. A
**viewer** can only look.

## 5. Reach people in your team's chat

Make an incoming webhook in Slack, Google Chat or Mattermost, and start Aegis with:

```bash
AEGIS_APPROVAL_WEBHOOK="https://..."  AEGIS_BASE_URL="https://aegis.yourcompany.com"
```

Each waiting payment then sends one message with a link. The link opens that payment on
its own page, and the person signs in to answer. Nothing is sent until you set this.

## 6. Put it on your network

Put it behind HTTPS, at an address your agents and approvers can reach, with
`AEGIS_TRUST_PROXY=1` if one proxy sits in front of it. With Docker:

```bash
docker build -f Dockerfile.company -t aegis .
docker run -p 8000:8000 -v aegis-data:/data -e AEGIS_BASE_URL=https://aegis.yourcompany.com aegis
docker logs ...        # the setup address is here
```

Run one copy only. Checking a payment and counting it has to be one step, and two copies
would each count alone.

## Looking after it

- **Back up `aegis-data`** with the server stopped, or with `sqlite3 aegis.db ".backup ..."`.
  Both files matter: without `keys.json` nobody can sign in, and old signatures can't be
  checked.
- **Keep the signing key elsewhere if you can.** The log catches someone who edits the
  database, but not someone who also has `keys.json`. Set `AEGIS_RECEIPT_KEY` and
  `AEGIS_SECRET` from your secret manager, using the values in that file.
- **If Aegis is down, nothing is paid.** That is deliberate. Your code gets a refusal.
- **If your payment code fails halfway**, the payment shows up under Waiting. Look at your
  bank, then say whether it was paid. Only that frees the invoice.
- **Download the log** from the page for your auditor. Each line has its signature.

## Bills from your accounting software

Under People, make the key for adding bills. It can do nothing else, and no agent should
have it.

```bash
curl -X POST http://127.0.0.1:8000/v1/bills -H "Authorization: Bearer THE_KEY" \
  -H "Content-Type: application/json" \
  -d '{"agent": "bills-bot", "bills": [{"payee": "Acme Supplies", "reference": "AC-15", "amount": 9000}]}'
```

## What it doesn't do yet

- Hold a live payment key and pay by itself. Your code pays.
- Sign people in with Google or Microsoft.
- Ask a second person before a vendor's bank account is changed. The change is in the log
  with a name on it, and the page asks for a phone call first.
- Read the invoice. It checks what the agent asks for, not whether goods arrived.
- Keep books in anything but rupees. Other currencies are converted at a fixed rate table
  before the limits are checked.
