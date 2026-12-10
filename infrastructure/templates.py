import time

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory="templates")

# Cache-buster for /static scripts: <script src="/static/js/x.js?v={{ static_v }}">.
# Changes on every server start, so browsers fetch the new JS after a deploy
# instead of running a stale cached copy against a newer page.
templates.env.globals["static_v"] = str(int(time.time()))
