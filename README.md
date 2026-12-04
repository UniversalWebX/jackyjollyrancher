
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

## Alerts when Jacky replies in chat

Students get an alert when an admin replies and they are not looking at the site.

* **Browser notifications** need no setup. The site makes its own push keys the first time and keeps them in the
  database (they are saved in the private GitHub backup). Students tap **Turn on notifications** in the chat box.
  On iPhone they must first use Share, then **Add to Home Screen**, and open the site from the home screen icon.
* **Email** uses Brevo's free plan (300 emails a day) over HTTPS, because Render's free plan blocks normal email
  ports. Create a free Brevo account, verify a sender address (Senders & IP), create an API key (SMTP & API), then in
  Render add `BREVO_API_KEY` and `EMAIL_FROM` (the verified sender). Optional: `EMAIL_FROM_NAME`.
  Students who signed up with an email get emails automatically; students who signed up with a phone number can add
  an email in the chat box. At most one email per person per 10 minutes.

## Staff logins

Staff (Jacky, Naveed, Darian, Mansack) log in at `/admin/login` by picking their name and typing a password.
By default everyone uses `ADMIN_PASSWORD`. To give someone their own password, add an environment variable on Render:
`STAFF_PASSWORD_JACKY`, `STAFF_PASSWORD_NAVEED`, `STAFF_PASSWORD_DARIAN`, `STAFF_PASSWORD_MANSACK`.
Staff notifications use the same web-push keys as student alerts (nothing extra to set up).
