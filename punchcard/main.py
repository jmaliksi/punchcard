import calendar
import itertools
import json
import secrets
import sqlite3
import os
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from fastapi import Depends, FastAPI, Request, HTTPException, status, Form
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jose import JWTError, jwt
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from typing import Annotated, Optional


DATABASE = 'data/db.db'

# JWT Configuration
SECRET_KEY = os.environ.get('PUNCHCARD_SECRET_KEY', secrets.token_urlsafe(32))
ALGORITHM = "HS256"
SESSION_DURATION_DAYS = int(os.environ.get('PUNCHCARD_SESSION_DURATION', 30))
SYNC_INTERVAL_MS = int(os.environ.get('PUNCHCARD_SYNC_INTERVAL', 30 * 60 * 1000))

app = FastAPI(
    title='Punchcard',
    version='2.0.0',
    openapi_url=None,
    docs_url=None,
    redoc_url=None,
)

# Mount static files
app.mount("/static", StaticFiles(directory="static"), name="static")

# Check if authentication is required
AUTH_REQUIRED = bool(os.environ.get('PUNCHCARD_USERNAME') or os.environ.get('PUNCHCARD_PASSWORD'))

limiter = Limiter(
    key_func=get_remote_address,
    default_limits=['1/second'],
)
app.state.limiter = limiter
app.add_exception_handler(429, _rate_limit_exceeded_handler)

templates = Jinja2Templates(directory="templates")


def create_jwt_token() -> str:
    expire = datetime.utcnow() + timedelta(days=SESSION_DURATION_DAYS)
    to_encode = {"exp": expire, "type": "session"}
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def verify_jwt_token(token: str) -> bool:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload.get("type") == "session"
    except JWTError:
        return False


@contextmanager
def db():
    con = sqlite3.connect(DATABASE)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


@app.on_event("startup")
async def bootstrap_db():
    with db() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS punchcards (id TEXT PRIMARY KEY, year INTEGER NOT NULL, label TEXT, punches TEXT)')
    print('bootstrapped DB')


class Punchcard:
    def __init__(self, year: int, label: str = ''):
        self._id = uuid.uuid4()
        self._year = year
        self._label = label
        self._punched = set()

    @classmethod
    def load_json(cls, data: [dict, str]) -> 'Punchcard':
        if isinstance(data, str):
            data = json.loads(data)
        punchcard = Punchcard(data['year'], data['label'])
        punchcard._id = data['id']
        punchcard._punched = {(m, d) for m, d in data['punches']}
        return punchcard

    @classmethod
    def get_db(cls, id: str) -> 'Punchcard':
        with db() as conn:
            row = conn.execute('SELECT * FROM punchcards WHERE id = ?', (id, )).fetchone()
            return cls.load_json(row['punches'])

    def punch(self, month: int, day: int, punch=True) -> bool:
        if month <= 0 or month > 12:
            raise IndexError(f'month {month} out of range')
        if day <= 0 or day > calendar.monthrange(self._year, month)[1]:
            raise IndexError(f'day {day} out of range for month {month}')
        if punch:
            self._punched.add((month, day))
        else:
            if (month, day) in self._punched:
                self._punched.remove((month, day))
        return punch

    def punchgrid(self):
        grid = [['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec']]
        for date in range(1, 32):
            row = []
            for month in range(1, 13):
                if date <= calendar.monthrange(self._year, month)[1]:
                    row.append((date, (month, date) in self._punched))
                else:
                    row.append((-1, False))
            grid.append(row)
        return grid

    def to_json(self) -> dict:
        return {
            'id': str(self._id),
            'year': self._year,
            'label': self._label,
            'punches': list(self._punched),
        }

    def save(self):
        with db() as conn:
            punches = json.dumps(self.to_json())
            conn.execute('INSERT INTO punchcards (id, year, label, punches) VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET label=?, punches=?;', (
                str(self._id),
                self._year,
                self._label,
                punches,
                self._label,
                punches,
            ))

    def to_template_var(self) -> dict:
        return {
            'id': self._id,
            'year': self._year,
            'punches': self.punchgrid(),
            'label': self._label,
        }


TOKENS_DIR = 'data/tokens'


def valid_api_token(request: Request) -> bool:
    """Check the Authorization: Bearer <token> header against data/tokens/.

    Each file in TOKENS_DIR is one live token (filename = name, content =
    token string). Revoking a token means deleting its file.
    """
    header = request.headers.get('authorization', '')
    if header[:7].lower() != 'bearer ':
        return False
    presented = header[7:].strip()
    if not presented or not os.path.isdir(TOKENS_DIR):
        return False
    for name in os.listdir(TOKENS_DIR):
        path = os.path.join(TOKENS_DIR, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path) as f:
                stored = f.read().strip()
        except OSError:
            continue
        if stored and secrets.compare_digest(presented, stored):
            return True
    return False


def auth(request: Request):
    """HTML routes: session cookie or API token; redirect to login on failure."""
    # If no credentials are configured, skip authentication
    if not AUTH_REQUIRED:
        return True

    # Check for JWT session cookie
    session_token = request.cookies.get('punchcard_session')
    if session_token and verify_jwt_token(session_token):
        return True

    # Check for a long-lived API token
    if valid_api_token(request):
        return True

    # If no valid session, redirect to login page
    raise HTTPException(
        status_code=status.HTTP_302_FOUND,
        headers={"Location": "/login"}
    )


def auth_json(request: Request):
    """JSON API routes (state, punch): cookie or token; 401 on failure."""
    if not AUTH_REQUIRED:
        return True

    session_token = request.cookies.get('punchcard_session')
    if session_token and verify_jwt_token(session_token):
        return True

    if valid_api_token(request):
        return True

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


def auth_write(request: Request):
    """Card CRUD: session cookie only (or auth disabled); redirect on failure.

    API tokens authenticate reads and punches (via `auth`/`auth_json`), but
    never card CRUD — these routes reject them.
    """
    if not AUTH_REQUIRED:
        return True

    session_token = request.cookies.get('punchcard_session')
    if session_token and verify_jwt_token(session_token):
        return True

    raise HTTPException(
        status_code=status.HTTP_302_FOUND,
        headers={"Location": "/login"}
    )


@app.get('/')
async def index():
    return RedirectResponse(url='/punchcard', status_code=302)


async def render_punchcard_page(request: Request, year: int, widget: bool) -> HTMLResponse:
    context = {
        "year": year,
        "years": [],
        "punchcards": [],
        "today": {
            "month": date.today().month,
            "date": date.today().day,
        },
        'auto_refresh_timeout': int(os.environ.get('PUNCHCARD_AUTO_REFRESH_TIMEOUT', -1)),
        'sync_interval': SYNC_INTERVAL_MS,
        'widget': widget,
    }
    with db() as conn:
        context['years'] = [row['year'] for row in conn.execute('SELECT distinct(year) FROM punchcards ORDER BY year DESC')]
        if year == -1 and context['years']:
            year = context['years'][0]
            context['year'] = year
        context['punchcards'] = [Punchcard.load_json(row['punches']).to_template_var() for row in conn.execute('SELECT * FROM punchcards WHERE year=? ORDER BY label', (year,))]

    response = templates.TemplateResponse(
        request=request,
        name='punchcard.html',
        context=context,
    )

    if not request.cookies.get('punchcard_session'):
        jwt_token = create_jwt_token()
        response.set_cookie(
            key='punchcard_session',
            value=jwt_token,
            max_age=SESSION_DURATION_DAYS * 24 * 60 * 60,
            httponly=True,
            secure=True,
            samesite='lax'
        )

    return response


@app.get('/punchcard', response_class=HTMLResponse)
async def get_punchcard(request: Request, authed: Annotated[bool, Depends(auth)], year: int = -1, widget: bool = False):
    if widget:
        return RedirectResponse(url=f'/widget?year={year}' if year != -1 else '/widget', status_code=302)
    return await render_punchcard_page(request, year, widget=False)


@app.get('/widget', response_class=HTMLResponse)
async def get_widget(request: Request, authed: Annotated[bool, Depends(auth)], year: int = -1):
    return await render_punchcard_page(request, year, widget=True)


@app.get('/punchcard/state')
async def punchcard_state(authed: Annotated[bool, Depends(auth_json)], year: int = -1):
    with db() as conn:
        if year == -1:
            row = conn.execute('SELECT year FROM punchcards ORDER BY year DESC LIMIT 1').fetchone()
            if row:
                year = row['year']
        cards = [Punchcard.load_json(r['punches']).to_json() for r in conn.execute('SELECT * FROM punchcards WHERE year=? ORDER BY label', (year, ))]
    return {
        'year': year,
        'today': {
            'month': date.today().month,
            'date': date.today().day,
        },
        'punchcards': cards,
    }


class PunchBody(BaseModel):
    month: int
    day: int
    punch: bool


@app.put('/punchcard/{id}/punch')
@limiter.limit("10/second")
async def punch_punchcard(request: Request, id: str, punch: PunchBody, authed: Annotated[bool, Depends(auth_json)]):
    punchcard = Punchcard.get_db(id)
    punchcard.punch(punch.month, punch.day, punch.punch)
    punchcard.save()
    return {'ok': True}


class NewPunchcard(BaseModel):
    year: int
    label: str


@app.post('/punchcard')
async def create_punchcard(punchcard: NewPunchcard, authed: Annotated[bool, Depends(auth_write)]):
    pc = Punchcard(punchcard.year, punchcard.label)
    pc.save()
    return {'ok': True}


@app.delete('/punchcard/{id}')
async def delete_punchcard(id: str, authed: Annotated[bool, Depends(auth_write)]):
    with db() as conn:
        conn.execute('DELETE FROM punchcards WHERE id=?', (id, ))
    return {'ok': True}


class UpdatePunchcard(BaseModel):
    year: Optional[int] = None
    label: Optional[str] = None


class LoginResponse(BaseModel):
    success: bool
    message: str


@app.put('/punchcard/{id}')
async def update_punchcard(id: str, authed: Annotated[bool, Depends(auth_write)], update: UpdatePunchcard):
    # crud more like piece of crud amirite
    pc = Punchcard.get_db(id)
    if update.year is not None:
        pc._year = update.year
    if update.label is not None:
        pc._label = update.label
    pc.save()
    return {'ok': True}


@app.get('/login', response_class=HTMLResponse)
async def login_page(request: Request, error: str = None, username: str = None):
    """Display the login form."""
    return templates.TemplateResponse(
        request=request,
        name='login.html',
        context={'error': error, 'username': username}
    )


@app.post('/login')
async def login(
    request: Request,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()]
):
    """Process login credentials and set session cookie."""
    u = os.environ.get('PUNCHCARD_USERNAME', '')
    p = os.environ.get('PUNCHCARD_PASSWORD', '')
    
    # If no credentials are configured, redirect to punchcard
    if not (u or p):
        return RedirectResponse(url='/punchcard', status_code=302)
    
    # Validate credentials
    username_good = secrets.compare_digest(username, u)
    pw_good = secrets.compare_digest(password, p)
    
    if not (username_good and pw_good):
        # Return to login page with error
        return templates.TemplateResponse(
            request=request,
            name='login.html',
            context={'error': 'Invalid username or password', 'username': username}
        )
    
    # Create JWT token and set cookie
    jwt_token = create_jwt_token()
    response = RedirectResponse(url='/punchcard', status_code=302)
    response.set_cookie(
        key='punchcard_session',
        value=jwt_token,
        max_age=SESSION_DURATION_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=True,
        samesite='lax'
    )
    
    return response


@app.get('/logout')
async def logout():
    """Logout endpoint that clears the session cookie."""
    response = RedirectResponse(url='/login', status_code=302)
    response.delete_cookie('punchcard_session')
    return response


@app.get('/robots.txt', response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /"
