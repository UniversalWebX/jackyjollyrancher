
## Real phone check (texted code) - optional
With three settings the site texts a 6-digit code to every number at sign-up (and when someone signs in on a
new device), so only people who actually hold the number get in. Without them the site only checks that the
number's format looks real.

1. Make a Twilio account, then in the Twilio Console create a **Verify service** (Verify > Services > Create).
2. In Render > your web service > Environment add:
   - `TWILIO_ACCOUNT_SID` (starts with AC), `TWILIO_AUTH_TOKEN`, `TWILIO_VERIFY_SERVICE_SID` (starts with VA)
   - optional: `SMS_DAILY_CAP` (default 150 texts a day, protects your bill), `ALLOW_INTL_SMS=1` (default: US/Canada only)
3. Save. The admin page then says "Phone check: texted codes ON".

Twilio trial accounts can only text numbers you have verified in Twilio; upgrade the account for the public.
Each text costs money (see Twilio's pricing), which is why names/numbers that look fake are rejected *before* a
text is sent, codes are limited per person and per day, and non-US/Canada numbers are off by default.
