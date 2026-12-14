"""Jacky's Jolly Ranchers has shut down.

Every address on the site shows the same shut down page. There are no
sign-ups, logins, orders, admin pages or notifications, and the app
reads and writes no stored data.
"""
from flask import Flask, Response

app = Flask(__name__)

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Shut down</title>
<link rel="icon" href="/static/favicon.ico">
<style>
  :root{color-scheme:light dark}
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
       background:#f6f7f9;color:#1c2230;text-align:center;padding:24px;box-sizing:border-box}
  @media (prefers-color-scheme:dark){body{background:#11141b;color:#e8ebf2}}
  h1{font-size:2.4rem;margin:0 0 .4rem}
  p{margin:0;opacity:.75}
</style>
</head>
<body>
  <main>
    <h1>Shut down</h1>
    <p>Jacky's Jolly Ranchers is closed and no longer takes orders.</p>
  </main>
</body>
</html>
"""


@app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
@app.route("/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def shut_down(path):
    return Response(PAGE, status=200, mimetype="text/html",
                    headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    app.run(port=5000)
