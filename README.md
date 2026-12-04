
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

Staff (Jacky, Naveed, Darian, Mani 🐒) log in at `/admin/login` by picking their name and typing a password.
By default everyone uses `ADMIN_PASSWORD`. To give someone their own password, add an environment variable on Render:
`STAFF_PASSWORD_JACKY`, `STAFF_PASSWORD_NAVEED`, `STAFF_PASSWORD_DARIAN`, `STAFF_PASSWORD_MANSACK`.
Staff notifications use the same web-push keys as student alerts (nothing extra to set up).
