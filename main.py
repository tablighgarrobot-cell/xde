import os, asyncio, sqlite3, json, logging, re, unicodedata, html, secrets
from html import escape as html_escape
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, BotCommand, BotCommandScopeDefault, BotCommandScopeAllPrivateChats
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from marketplace_store import Store, player_key as canonical_player_key
from sqlite_fsm import SQLiteFSMStorage
from emoji_utils import (
    apply_premium_emojis, load_emoji_config, plain_text_from_html, render_team_display, standard_emojis,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
TOKEN = os.getenv('BOT_TOKEN', '').strip()
OWNER_RAW = os.getenv('OWNER_ID', '').strip()
if not TOKEN or not OWNER_RAW or not OWNER_RAW.isdigit() or int(OWNER_RAW) <= 0:
    raise RuntimeError('لطفاً BOT_TOKEN و OWNER_ID معتبر را در Environment تنظیم کنید')
OWNER = int(OWNER_RAW)

def normalize_channel_id(raw):
    value = (raw or '').strip().strip('\"\'')
    if not value:
        return ''
    if re.fullmatch(r'-?\d+', value):
        chat_id = int(value)
        if chat_id >= 0:
            raise ValueError('شناسه عددی کانال باید منفی باشد و معمولاً با -100 شروع شود')
        return chat_id
    if value.startswith('https://t.me/') or value.startswith('http://t.me/'):
        value = value.split('t.me/', 1)[1].split('?', 1)[0].strip('/')
        if value.startswith('+') or value.startswith('joinchat/'):
            raise ValueError('برای کانال خصوصی باید شناسه عددی منفی کانال (معمولاً با -100) وارد شود، نه لینک دعوت')
    if value.startswith('@'):
        value = value[1:]
    if not re.fullmatch(r'[A-Za-z0-9_]{5,32}', value):
        raise ValueError('CHANNEL_ID باید شناسه عددی کانال یا نام کاربری عمومی کانال باشد')
    return '@' + value

try:
    CHANNEL = normalize_channel_id(os.getenv('CHANNEL_ID', ''))
except ValueError as exc:
    raise RuntimeError(f'CHANNEL_ID نامعتبر است: {exc}') from exc
DB = os.getenv('DB_PATH', 'market.db').strip() or 'market.db'

# --- Premium Emoji Configuration ---
EMOJI_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'premium_emojis.json')
CUSTOM_EMOJIS, TEAM_LOGOS, TEAM_LOGO_FALLBACKS, TEAM_LOGO_ALIASES = load_emoji_config(EMOJI_CONFIG_PATH)

# Telegram permits custom emoji in private/group messages only when the bot
# meets its Premium/Fragment eligibility rules. For channels, the eligibility
# is stricter: the bot must have purchased additional usernames on Fragment.
# We try custom emoji once by default, then remember the standard fallback if
# Telegram rejects them. Set BOT_CUSTOM_EMOJI=0 or CHANNEL_CUSTOM_EMOJI=0 to
# force ordinary Unicode emoji from the start.
def _emoji_enabled(raw_value):
    return str(raw_value or 'auto').strip().lower() not in {'0', 'false', 'no', 'off', 'disabled'}

BOT_CUSTOM_EMOJI_STATE = None if _emoji_enabled(os.getenv('BOT_CUSTOM_EMOJI', 'auto')) else False
BUTTON_CUSTOM_EMOJI_STATE = None if _emoji_enabled(os.getenv('BOT_BUTTON_CUSTOM_EMOJI', os.getenv('BOT_CUSTOM_EMOJI', 'auto'))) else False
CHANNEL_CUSTOM_EMOJI_STATE = None if _emoji_enabled(os.getenv('CHANNEL_CUSTOM_EMOJI', 'auto')) else False
# IDs that Telegram confirms as missing/invalid are individually suppressed;
# other club icons remain active instead of disabling the entire keyboard.
INVALID_CUSTOM_EMOJI_IDS = set()


def pe(text):
    """Convert configured Unicode emoji to Telegram custom-emoji HTML tags."""
    active = {emoji: emoji_id for emoji, emoji_id in CUSTOM_EMOJIS.items()
              if str(emoji_id) not in INVALID_CUSTOM_EMOJI_IDS}
    return apply_premium_emojis(text, active)


def plain_emojis(text):
    """Remove custom-emoji markup and keep its ordinary Unicode fallback."""
    return standard_emojis(text)

def team_display(name):
    """Render a club's Premium logo, suppressing only IDs verified as invalid."""
    active_logos = {team: emoji_id for team, emoji_id in TEAM_LOGOS.items()
                    if str(emoji_id) not in INVALID_CUSTOM_EMOJI_IDS}
    rendered = render_team_display(
        name, active_logos, TEAM_LOGO_FALLBACKS, TEAM_LOGO_ALIASES,
        use_custom_emoji=BOT_CUSTOM_EMOJI_STATE is not False,
    )
    return rendered if rendered is not None else pe(html_escape(str(name or '')))

def team_keyboard_display(name):
    """Plain team label used as the button text; the logo is a Telegram button icon."""
    return clean_input(str(name or ''))


def _team_match_key(value):
    value = unicodedata.normalize('NFKC', str(value or '')).casefold()
    value = value.replace('\u200c', '').replace('\u200b', '').replace('\ufeff', '')
    value = value.translate(str.maketrans({'ي': 'ی', 'ى': 'ی', 'ك': 'ک', 'ۀ': 'ه', 'ة': 'ه'}))
    value = re.sub(r'[\u064b-\u065f\u0670]', '', value)
    value = re.sub(r"[.،,؛:()\[\]{}_-]+", '', value)
    # Match whitespace variants such as «منچستر یونایتد» to «منچستریونایتد».
    return re.sub(r'\s+', '', value)


def _canonical_team_logo_name(name):
    wanted = _team_match_key(clean_input(name))
    for team_name in TEAM_LOGOS:
        if _team_match_key(team_name) == wanted:
            return team_name
    for alias, canonical in TEAM_LOGO_ALIASES.items():
        if _team_match_key(alias) == wanted:
            return canonical
    for team_name in TEAM_LOGO_FALLBACKS:
        if _team_match_key(team_name) == wanted:
            return team_name
    return None


def _team_logo_data(name):
    canonical = _canonical_team_logo_name(name)
    if canonical and canonical in TEAM_LOGOS:
        return str(TEAM_LOGOS[canonical]), TEAM_LOGO_FALLBACKS.get(canonical, '⚽')
    if canonical and canonical in TEAM_LOGO_FALLBACKS:
        return None, TEAM_LOGO_FALLBACKS[canonical]
    return None, '⚽'


def team_keyboard_button(name):
    """Use the club's real premium logo in supported Telegram keyboards."""
    emoji_id, fallback = _team_logo_data(name)
    label = team_keyboard_display(name)
    if emoji_id and emoji_id not in INVALID_CUSTOM_EMOJI_IDS and BUTTON_CUSTOM_EMOJI_STATE is not False:
        return KeyboardButton(text=label, icon_custom_emoji_id=emoji_id, style='primary')
    return KeyboardButton(text=f'{fallback} {label}'.strip(), style='primary')


def team_keyboard_markup(teams):
    # Keep the club order aligned with the reference-image sequence stored in
    # premium_emojis.json. Newly-added teams without a reference logo follow
    # alphabetically and use the neutral football fallback.
    logo_order = {_team_match_key(name): index for index, name in enumerate(TEAM_LOGOS)}
    def order_key(row):
        display_name = team_keyboard_display(row['name'])
        canonical = _canonical_team_logo_name(display_name)
        key = _team_match_key(canonical or display_name)
        return (logo_order.get(key, 10**9), key)
    ordered = sorted(teams, key=order_key)
    buttons = [team_keyboard_button(row['name']) for row in ordered]
    # Use two columns to keep long league/team lists compact and consistent.
    rows = [[KeyboardButton(text='🔎 جست‌وجو', style='primary')]]
    rows.extend(buttons[index:index + 2] for index in range(0, len(buttons), 2))
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True,
                               input_field_placeholder='تیم موردنظر را انتخاب کنید…')


def _persist_team_emoji(team_name, emoji_id=None, fallback_emoji=None):
    """Persist a team-specific Premium emoji ID and/or ordinary emoji fallback."""
    global TEAM_LOGOS, TEAM_LOGO_FALLBACKS, TEAM_LOGO_ALIASES
    with open(EMOJI_CONFIG_PATH, 'r', encoding='utf-8') as source:
        config = json.load(source)
    logos = config.setdefault('team_logos', {})
    fallbacks = config.setdefault('team_logo_fallbacks', {})
    # Replace a normalized-name match rather than creating duplicate aliases.
    existing = next((name for name in list(logos) + list(fallbacks)
                     if _team_match_key(name) == _team_match_key(team_name)), team_name)
    if emoji_id:
        logos[existing] = str(emoji_id)
    if fallback_emoji:
        fallbacks[existing] = fallback_emoji
    with open(EMOJI_CONFIG_PATH, 'w', encoding='utf-8') as target:
        json.dump(config, target, ensure_ascii=False, indent=2)
        target.write('\n')
    _, TEAM_LOGOS, TEAM_LOGO_FALLBACKS, TEAM_LOGO_ALIASES = load_emoji_config(EMOJI_CONFIG_PATH)


def _extract_leading_emoji(value):
    """Return (leading emoji, remaining name), preserving joined emoji sequences."""
    from emoji_utils import _consume_emoji_component
    text = str(value or '').strip()
    end = _consume_emoji_component(text, 0) if text else 0
    if end:
        return text[:end].strip(), text[end:].strip()
    return None, text


def _custom_icon_fallbacks():
    fallbacks = {str(emoji_id): emoji for emoji, emoji_id in CUSTOM_EMOJIS.items()}
    fallbacks.update({str(emoji_id): TEAM_LOGO_FALLBACKS.get(name, '⚽')
                      for name, emoji_id in TEAM_LOGOS.items()})
    return fallbacks


CUSTOM_ICON_FALLBACKS = _custom_icon_fallbacks()


def _custom_icon_id(emoji):
    wanted = str(emoji or '').replace('\ufe0f', '').replace('\ufe0e', '')
    for candidate, emoji_id in CUSTOM_EMOJIS.items():
        icon_id = str(emoji_id)
        if (str(candidate).replace('\ufe0f', '').replace('\ufe0e', '') == wanted
                and icon_id not in INVALID_CUSTOM_EMOJI_IDS
                and BUTTON_CUSTOM_EMOJI_STATE is not False):
            return icon_id
    return None


def _button_style(label, default='primary'):
    value = str(label or '').casefold()
    if any(word in value for word in ('لغو', 'حذف', 'رد ', 'رد خرید', 'cancel', 'delete', 'reject')):
        return 'danger'
    if any(word in value for word in ('تأیید', 'تایید', 'نهایی', 'ثبت', 'approve', 'confirm')):
        return 'success'
    return default


def inline_button(label, callback_data, style=None):
    """Create a styled inline button and promote a leading emoji to its premium icon."""
    raw = str(label or '')
    icon_id = None
    fallback = None

    custom_tag = re.match(
        r'^\s*<tg-emoji\b[^>]*emoji-id=[\"\']?(\d+)[\"\']?[^>]*>(.*?)</tg-emoji>\s*',
        raw, flags=re.IGNORECASE | re.DOTALL
    )
    if custom_tag:
        icon_id = custom_tag.group(1)
        fallback = standard_emojis(custom_tag.group(2))
        raw = raw[custom_tag.end():]
    else:
        for emoji, candidate_id in sorted(CUSTOM_EMOJIS.items(), key=lambda item: len(item[0]), reverse=True):
            if raw.startswith(emoji):
                icon_id = str(candidate_id)
                fallback = emoji
                raw = raw[len(emoji):]
                if raw.startswith('\ufe0f') or raw.startswith('\ufe0e'):
                    raw = raw[1:]
                raw = raw.lstrip()
                break

    text = plain_emojis(raw).strip()
    kwargs = {'text': text, 'callback_data': callback_data,
              'style': style or _button_style(label)}
    if (icon_id and icon_id.isdigit() and icon_id not in INVALID_CUSTOM_EMOJI_IDS
            and BUTTON_CUSTOM_EMOJI_STATE is not False):
        kwargs['icon_custom_emoji_id'] = icon_id
    elif fallback:
        kwargs['text'] = f'{fallback} {text}'.strip()
    return InlineKeyboardButton(**kwargs)


def _markup_buttons(markup):
    if isinstance(markup, ReplyKeyboardMarkup):
        for row in markup.keyboard:
            yield from row
    elif isinstance(markup, InlineKeyboardMarkup):
        for row in markup.inline_keyboard:
            yield from row


def _markup_has_custom_icons(markup):
    return any(getattr(button, 'icon_custom_emoji_id', None) for button in _markup_buttons(markup)) if markup else False


def _markup_with_fallback_icons(markup, *, drop_styles=False):
    """Remove Premium button icons and put their Unicode equivalents in button text."""
    if isinstance(markup, ReplyKeyboardMarkup):
        rows = []
        for row in markup.keyboard:
            new_row = []
            for button in row:
                emoji_id = getattr(button, 'icon_custom_emoji_id', None)
                text = button.text
                if emoji_id:
                    fallback = CUSTOM_ICON_FALLBACKS.get(str(emoji_id), '⚽')
                    text = f'{fallback} {text}'.strip()
                update = {'text': text, 'icon_custom_emoji_id': None}
                if drop_styles:
                    update['style'] = None
                new_row.append(button.model_copy(update=update))
            rows.append(new_row)
        return markup.model_copy(update={'keyboard': rows})
    if isinstance(markup, InlineKeyboardMarkup):
        rows = []
        for row in markup.inline_keyboard:
            new_row = []
            for button in row:
                emoji_id = getattr(button, 'icon_custom_emoji_id', None)
                text = button.text
                if emoji_id:
                    fallback = CUSTOM_ICON_FALLBACKS.get(str(emoji_id), '⚽')
                    text = f'{fallback} {text}'.strip()
                update = {'text': text, 'icon_custom_emoji_id': None}
                if drop_styles:
                    update['style'] = None
                new_row.append(button.model_copy(update=update))
            rows.append(new_row)
        return markup.model_copy(update={'inline_keyboard': rows})
    return markup


def _button_feature_rejected(exc):
    message = str(exc).casefold()
    return any(term in message for term in (
        'icon_custom_emoji_id', 'icon-custom-emoji-id', 'keyboardbuttonstyle', 'inlinekeyboardbuttonstyle',
        'button style', 'button_style', 'style field', 'custom emoji icon'
    ))

def player_key(value):
    return canonical_player_key(value)


def ascii_digits(value):
    table = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')
    return (value or '').translate(table)



def parse_bounded_int(raw, *, minimum=0, maximum=999_999_999_999):
    value = ascii_digits(str(raw or '').replace(',', '').replace('٬', '').strip())
    if not value or len(value) > len(str(maximum)) or not value.isdigit():
        raise ValueError('عدد نامعتبر است')
    number = int(value)
    if number < minimum or number > maximum:
        raise ValueError('عدد خارج از محدوده است')
    return number

def clean_input(text):
    """Strip team badges, country flags and custom-emoji markup from selected labels."""
    text = re.sub(r'<tg-emoji[^>]*>.*?</tg-emoji>', '', str(text or ''), flags=re.DOTALL)
    for flag in ('🏟', '🏴', '🇬🇧', '🇪🇸', '🇮🇹', '🇩🇪', '🇫🇷'):
        text = text.replace(flag, '')
    text = re.sub(r'[\U000E0020-\U000E007F]', '', text)
    # Reply-keyboard team labels use ordinary club-specific fallbacks. Remove them
    # before matching the label to a stored team name. Longest first avoids partials.
    for fallback in sorted(set(TEAM_LOGO_FALLBACKS.values()), key=len, reverse=True):
        text = text.replace(fallback, '')
    return re.sub(r'\s+', ' ', text).strip()
# -----------------------------

if DB != ':memory:':
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
d = sqlite3.connect(DB, check_same_thread=False, timeout=15)
d.row_factory = sqlite3.Row
d.execute('PRAGMA foreign_keys=ON')
d.execute('PRAGMA busy_timeout=15000')
d.execute('PRAGMA journal_mode=WAL')
d.executescript('''
CREATE TABLE IF NOT EXISTS owners(tg INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS teams(id INTEGER PRIMARY KEY, tg INTEGER UNIQUE, name TEXT UNIQUE, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS team_managers(team_id INTEGER NOT NULL, tg INTEGER NOT NULL UNIQUE, PRIMARY KEY(team_id,tg), FOREIGN KEY(team_id) REFERENCES teams(id));
CREATE TABLE IF NOT EXISTS pending_teams(name TEXT PRIMARY KEY, username TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS deals(id INTEGER PRIMARY KEY, player TEXT, pos TEXT, old INTEGER, new INTEGER, amount INTEGER, duration TEXT, status TEXT, turn INTEGER, proposer INTEGER);
''');
# Bring pre-existing installations up to the columns consumed by the
# startup seeding and management code before those statements execute.
for _table, _column, _definition in (
    ('teams', 'tg', 'INTEGER'),
    ('teams', 'name', 'TEXT'),
    ('teams', 'active', 'INTEGER NOT NULL DEFAULT 1'),
    ('pending_teams', 'name', 'TEXT'),
    ('pending_teams', 'username', 'TEXT'),
    ('deals', 'player', 'TEXT'),
    ('deals', 'pos', 'TEXT'),
    ('deals', 'old', 'INTEGER'),
    ('deals', 'new', 'INTEGER'),
    ('deals', 'amount', 'INTEGER NOT NULL DEFAULT 0'),
    ('deals', 'duration', 'TEXT'),
    ('deals', 'status', 'TEXT'),
    ('deals', 'turn', 'INTEGER'),
    ('deals', 'proposer', 'INTEGER'),
):
    _columns = {row[1] for row in d.execute(f'PRAGMA table_info({_table})')}
    if _column not in _columns:
        d.execute(f'ALTER TABLE {_table} ADD COLUMN {_column} {_definition}')
d.execute('UPDATE teams SET active=1 WHERE active IS NULL')
d.commit()

d.executescript('''
CREATE TABLE IF NOT EXISTS player_ownership(
    player_key TEXT PRIMARY KEY,
    player TEXT NOT NULL,
    team_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(team_id) REFERENCES teams(id)
);
CREATE TABLE IF NOT EXISTS player_listings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player TEXT NOT NULL,
    player_key TEXT NOT NULL,
    seller_team INTEGER NOT NULL,
    price INTEGER NOT NULL CHECK(price >= 0),
    status TEXT NOT NULL DEFAULT 'active',
    buyer_team INTEGER,
    buyer_tg INTEGER,
    position TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(seller_team) REFERENCES teams(id),
    FOREIGN KEY(buyer_team) REFERENCES teams(id)
);
''')
 

for _column, _definition in (("swap_player", "TEXT"), ("swap_cash", "INTEGER DEFAULT 0"), ("turn_team", "INTEGER")):
 try: d.execute(f'ALTER TABLE deals ADD COLUMN {_column} {_definition}')
 except sqlite3.OperationalError as _e:
  if 'duplicate column name' not in str(_e).lower(): raise
d.execute('INSERT OR IGNORE INTO owners(tg) VALUES(?)',(OWNER,))

SEED_TEAMS = [
('🇬🇧 منچسترسیتی','PvLoc'),('🇬🇧 لیورپول','SHSPBH_10'),('🇬🇧 آرسنال','HP_AMYT'),('🇬🇧 چلسی','mahanam47'),('🇬🇧 منچستریونایتد','DarkLineDX'),('🇬🇧 تاتنهام','KaDurant'),('🇬🇧 استون ویلا','Liv_41148'),('🇬🇧 نیوکاسل','Arman_arm17'),('🇬🇧 برایتون','mohamadovg'),('🇬🇧 ناتینگهام فارست','SaM5uz'),('🇬🇧 وستهم','AntonyR14'),('🇬🇧 بورنموث','Gojo_7777'),('🇬🇧 برنتفورد','Alone55776'),('🇬🇧 کریستال پالاس','ABTINI654'),('🇬🇧 فولام','armanam17'),('🇬🇧 ولورهمپتون','sadra_citi'),('🇬🇧 اورتون','6886134800'),('🇬🇧 لسترسیتی','Cero_Miedo12'),('🇬🇧 ساوتهمپتون','AmirHossein_Zanjaniii'),('🇬🇧 ایپسویچ تاون','a_Manchester_fan'),
('🇪🇸 رئال مادرید','HA76500o'),('🇪🇸 بارسلونا','parsa_pzz'),('🇪🇸 اتلتیکو مادرید','Sohiisa10'),('🇪🇸 اتلتیک بیلبائو','MehradX7'),('🇪🇸 رئال سوسیداد','Amir_1819A_L'),('🇪🇸 رئال بتیس','Pandagh45'),('🇪🇸 ویارئال','Lathbruki'),('🇪🇸 والنسیا','Mandelorian_09'),('🇪🇸 خیرونا','Mountain_Guardian26'),('🇪🇸 سویا','dirty_justice'),('🇪🇸 سلتاویگو','AMIR_HH_91'),('🇪🇸 اوساسونا','nobody_12455'),('🇪🇸 آلاوس','Naweed84'),('🇪🇸 ختافه','At113k'),('🇪🇸 مایورکا','xTaNoL'),('🇪🇸 رایو وایکانو','Amir_Sh1390'),('🇪🇸 لگانس','Devil_02008'),('🇪🇸 اسپانیول','Amjvc'),('🇪🇸 وایادولید','Callme_sepi'),('🇪🇸 لاس پالماس','SoHeiL_BaRcA'),
('🇮🇹 اینتر','AMIRPIK34'),('🇮🇹 میلان','AMIRKBIRR'),('🇮🇹 یوونتوس','IT1black'),('🇮🇹 ناپولی','KIANHOSINY17'),('🇮🇹 رم','BloodyWarForReVenge'),('🇮🇹 لاتزیو','Gr7mjo'),('🇮🇹 آتالانتا','Ygbm1123'),('🇮🇹 بولونیا','Amirhoseein427'),('🇮🇹 فیورنتینا','SEGMABOY8'),('🇮🇹 تورینو','Mehrad_HZ'),('🇮🇹 جنوا','Z_Wander'),('🇮🇹 مونزا','Amirsam12342678'),('🇮🇹 لچه','AMIRYAMAL100000'),('🇮🇹 اودینزه','KNmadrid'),('🇮🇹 کالیاری','Zel_al_sultaneh_87'),('🇮🇹 پارما','Pofiozhastam'),('🇮🇹 کومو','Pouyan27t'),('🇮🇹 ورونا','POUYA_TUG'),('🇮🇹 پیزا','AMIR_AZ_09'),('🇮🇹 ساسولو','PvHaZhiR'),
('🇩🇪 بایرن مونیخ','Mahdiyarw_rznw3'),('🇩🇪 دورتموند','MR_YELLOW1144'),('🇩🇪 بایرلورکوزن','NAVID_HB021'),('🇩🇪 لایپزیگ','Amir_Yeager1248'),('🇩🇪 اشتوتگارت','aalirez102'),('🇩🇪 مونشن‌گلادباخ','MeAcrisius'),('🇩🇪 وولفسبورگ','Amirrezaforoutan00'),('🇩🇪 فرایبورگ','dash_MeHrSaM'),('🇩🇪 ماینتس','RED_DE7IL'),('🇩🇪 وردربرمن','ARMINO18'),('🇩🇪 یونیون برلین','Ho3einkhorshidvand'),('🇩🇪 هوفنهایم','Gholammasnoei'),('🇩🇪 آگسبورگ','Sami12359'),('🇩🇪 کلن','ABASLOTF27'),('🇩🇪 سنت پائولی','Majid_X10'),
('🇫🇷 پاری‌سن‌ژرمن','Farzam_HD'),('🇫🇷 مارسی','MATIN9023N'),('🇫🇷 موناکو','FC_catalan_arvin'),('🇫🇷 لیون','RADIN_WWA'),('🇫🇷 لیل','Shayan9sh'),('🇫🇷 نیس','Im_100RAM'),('🇫🇷 رن','Rr_Ee_Zz'),('🇫🇷 استراسبورگ','Pouya_PSNK'),('🇫🇷 تولوز','RF11_YL19'),('🇫🇷 نانت','Amirrsam77777777'),('🇫🇷 برست','amir_tooni'),('🇫🇷 اوسر','AE_ibo'),
]
for _team_name, _manager in SEED_TEAMS:
    if _manager.isdigit():
        try: d.execute('INSERT OR IGNORE INTO teams(tg,name) VALUES(?,?)',(int(_manager),_team_name))
        except sqlite3.IntegrityError: pass
    else:
        d.execute('INSERT OR IGNORE INTO pending_teams(name,username) VALUES(?,?)',(_team_name,_manager.lower()))
d.execute('INSERT OR IGNORE INTO pending_teams(name,username) VALUES(?,NULL)',('🇩🇪 فرانکفورت',))

# مدیران تیم‌ها؛ هر باشگاه می‌تواند بیش از یک مدیر داشته باشد.
TEAM_MANAGER_SEEDS = [
('🇬🇧 منچسترسیتی',7409831923),('🇬🇧 لیورپول',2068420901),('🇬🇧 آرسنال',6251326915),('🇬🇧 چلسی',7905071517),('🇬🇧 منچستریونایتد',1234914290),('🇬🇧 تاتنهام',6458760178),('🇬🇧 نیوکاسل',5654331892),('🇬🇧 برایتون',6047620181),('🇬🇧 ناتینگهام فارست',8532666659),('🇬🇧 وستهم',1822948754),('🇬🇧 بورنموث',8947905353),('🇬🇧 برنتفورد',8993460367),('🇬🇧 کریستال پالاس',5933112899),('🇬🇧 ولورهمپتون',6593277488),('🇬🇧 لسترسیتی',8917115471),('🇬🇧 ایپسویچ تاون',8820295275),
('🇪🇸 رئال مادرید',7012790967),('🇪🇸 بارسلونا',8456938029),('🇪🇸 اتلتیکو مادرید',6356234225),('🇪🇸 اتلتیک بیلبائو',6239684139),('🇪🇸 رئال سوسیداد',8490279211),('🇪🇸 خیرونا',6417753400),('🇪🇸 سویا',8286727336),('🇪🇸 اوساسونا',7679432229),('🇪🇸 آلاوس',7681655893),('🇪🇸 ختافه',1945354665),('🇪🇸 مایورکا',6984675838),('🇪🇸 رایو وایکانو',7658275487),('🇪🇸 لگانس',6826004248),('🇪🇸 اسپانیول',6013907117),('🇪🇸 وایادولید',5464604844),('🇪🇸 لاس پالماس',8913526186),
('🇮🇹 اینتر',8402726593),('🇮🇹 میلان',6438740759),('🇮🇹 یوونتوس',7871961856),('🇮🇹 ناپولی',8641678396),('🇮🇹 رم',7973967188),('🇮🇹 لاتزیو',8863136909),('🇮🇹 آتالانتا',8828832257),('🇮🇹 بولونیا',7758940956),('🇮🇹 فیورنتینا',607498837),('🇮🇹 تورینو',6691583472),('🇮🇹 جنوا',6158589205),('🇮🇹 لچه',8862999773),('🇮🇹 اودینزه',6455252698),('🇮🇹 کالیاری',1244473240),('🇮🇹 پارما',1023296673),('🇮🇹 کومو',8886537420),('🇮🇹 پیزا',8188745731),('🇮🇹 ساسولو',8996284376),
('🇩🇪 بایرن مونیخ',7393468629),('🇩🇪 دورتموند',7379316377),('🇩🇪 بایرلورکوزن',82955270),('🇩🇪 لایپزیگ',7747654074),('🇩🇪 فرانکفورت',7231713859),('🇩🇪 اشتوتگارت',7743082044),('🇩🇪 مونشن‌گلادباخ',8835209821),('🇩🇪 مونشن‌گلادباخ',8486855343),('🇩🇪 وولفسبورگ',2026335122),('🇩🇪 فرایبورگ',9015552527),('🇩🇪 ماینتس',6332459703),('🇩🇪 وردربرمن',1784657034),('🇩🇪 یونیون برلین',7082046077),('🇩🇪 کلن',7473576698),('🇩🇪 سنت پائولی',7952627806),
('🇫🇷 پاری‌سن‌ژرمن',537354223),('🇫🇷 مارسی',5751367884),('🇫🇷 موناکو',8161471711),('🇫🇷 لیون',6808610790),('🇫🇷 لیل',6534679385),('🇫🇷 رن',1963020570),('🇫🇷 استراسبورگ',8831957232),('🇫🇷 تولوز',7373833440),('🇫🇷 نانت',5922511929),('🇫🇷 برست',7437077774),('🇫🇷 اوسر',7081068770),
]
for _name, _tg in TEAM_MANAGER_SEEDS:
    _row = d.execute('SELECT id,tg FROM teams WHERE name=?', (_name,)).fetchone()
    if _row is None:
        try:
            cur = d.execute('INSERT INTO teams(tg,name) VALUES(?,?)', (_tg,_name))
            _team_id = cur.lastrowid
        except sqlite3.IntegrityError:
            _row = d.execute('SELECT id,tg FROM teams WHERE tg=?', (_tg,)).fetchone()
            if _row is None: continue
            _team_id = _row['id']
    else:
        _team_id = _row['id']
    try: d.execute('INSERT OR IGNORE INTO team_managers(team_id,tg) VALUES(?,?)', (_team_id,_tg))
    except sqlite3.IntegrityError: pass
# مدیر اصلی قدیمی نیز در جدول مدیران ثبت شود.
d.execute('INSERT OR IGNORE INTO team_managers(team_id,tg) SELECT id,tg FROM teams WHERE active=1 AND tg IS NOT NULL')
# Remove league/country flags from stored team labels; club identity is its own logo, not the league flag.
for _row in d.execute('SELECT id,name FROM teams').fetchall():
    _clean_name = str(_row['name'] or '')
    for _flag in ('🇬🇧','🇪🇸','🇮🇹','🇩🇪','🇫🇷'):
        _clean_name = _clean_name.replace(_flag, '')
    _clean_name = re.sub(r'\s+', ' ', _clean_name).strip()
    if _clean_name and _clean_name != _row['name']:
        try: d.execute('UPDATE teams SET name=? WHERE id=?', (_clean_name, _row['id']))
        except sqlite3.IntegrityError: logging.warning('Skipped duplicate normalized team name: %s', _clean_name)
for _row in d.execute('SELECT name,username FROM pending_teams').fetchall():
    _clean_name = str(_row['name'] or '')
    for _flag in ('🇬🇧','🇪🇸','🇮🇹','🇩🇪','🇫🇷'):
        _clean_name = _clean_name.replace(_flag, '')
    _clean_name = re.sub(r'\s+', ' ', _clean_name).strip()
    if _clean_name and _clean_name != _row['name']:
        try: d.execute('UPDATE pending_teams SET name=? WHERE name=?', (_clean_name, _row['name']))
        except sqlite3.IntegrityError: logging.warning('Skipped duplicate pending team name: %s', _clean_name)
# مقداردهی turn_team برای قراردادهای قدیمی
try:
    d.execute('UPDATE deals SET turn_team=(SELECT tm.team_id FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.tg=deals.turn AND t.active=1 LIMIT 1) WHERE turn_team IS NULL')
except sqlite3.OperationalError: pass
d.commit()
store = Store(d)

def q(s,a=(),one=False):
 c=d.execute(s,a)
 if c.description is None:
  d.commit()
  return c.rowcount
 r=c.fetchall()
 return (r[0] if r else None) if one else r

def norm_username(value):
 value=(value or '').strip()
 for prefix in ('https://t.me/','http://t.me/','t.me/'):
  if value.lower().startswith(prefix):
   value=value[len(prefix):]
   break
 value=value.split('?',1)[0].strip().strip('/')
 if value.startswith('@'):
  value=value[1:]
 return value.lower()

def valid_username(value):
 return 5 <= len(value) <= 32 and value.replace('_','').isalnum() and value.isascii()

def team(uid): return q('SELECT t.* FROM teams t JOIN team_managers tm ON tm.team_id=t.id WHERE tm.tg=? AND t.active=1',(uid,),True)

def find_active_team_by_display(value):
    raw = unicodedata.normalize('NFKC', str(value or '')).strip().casefold()
    if not raw:
        return None
    rows = q('SELECT * FROM teams WHERE active=1 ORDER BY name')
    # Prefer the exact keyboard label (including country flag) whenever available.
    exact = [row for row in rows if unicodedata.normalize('NFKC', str(row['name'])).strip().casefold() == raw]
    if len(exact) == 1:
        return exact[0]
    wanted = unicodedata.normalize('NFKC', clean_input(value or '')).casefold().strip()
    matches = [row for row in rows if unicodedata.normalize('NFKC', clean_input(row['name'])).casefold().strip() == wanted]
    # Do not pick an arbitrary team if stripping flags makes names ambiguous.
    return matches[0] if len(matches) == 1 else None
def manager_ids(team_id): return [r['tg'] for r in q('SELECT tm.tg FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND t.active=1',(team_id,))]
def is_turn(uid, x):
    if not x:
        return False
    # Owners may act only when the workflow explicitly addresses them.
    if owner(uid) and x['turn'] == uid:
        return True
    if x['turn_team'] is not None:
        return bool(q(
            'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id '
            'WHERE tm.team_id=? AND tm.tg=? AND t.active=1',
            (x['turn_team'], uid), True
        ))
    # Compatibility for legacy deals: require an active current manager, not a stale turn field alone.
    return bool(x['turn'] == uid and q(
        'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id '
        'WHERE tm.tg=? AND t.active=1', (uid,), True
    ))

def owner(uid): return bool(q('SELECT 1 FROM owners WHERE tg=?',(uid,),True))
def allowed(uid): return owner(uid) or bool(team(uid))

def kb(rows, style='danger'):
 return InlineKeyboardMarkup(inline_keyboard=[[inline_button(a, b, style=style) for a, b in row] for row in rows])

def _reply_button(label, emoji, style='primary'):
 icon_id = _custom_icon_id(emoji)
 if icon_id and icon_id.isdigit():
  return KeyboardButton(text=label, icon_custom_emoji_id=icon_id, style=style)
 return KeyboardButton(text=f'{emoji} {label}'.strip(), style=style)

# The same position selector is used in contracts and marketplace listings.
# ReplyKeyboardButton.style renders coloured buttons in Telegram clients that
# support Bot API keyboard-button styles; safe_answer has a plain fallback.
PLAYER_POSITION_OPTIONS = [
 ('🧤 گلر', 'گلر', 'success'),
 ('🛡 دفاع راست', 'دفاع راست', 'primary'),
 ('🛡 دفاع چپ', 'دفاع چپ', 'primary'),
 ('🛡 دفاع وسط', 'دفاع وسط', 'primary'),
 ('⚙️ هافبک دفاعی', 'هافبک دفاعی', 'primary'),
 ('🎯 هافبک هجومی', 'هافبک هجومی', 'success'),
 ('➡️ هافبک راست', 'هافبک راست', 'primary'),
 ('⬅️ هافبک چپ', 'هافبک چپ', 'primary'),
 ('⚡ وینگر راست', 'وینگر راست', 'success'),
 ('⚡ وینگر چپ', 'وینگر چپ', 'success'),
 ('⚽ مهاجم نوک', 'مهاجم نوک', 'danger'),
 ('🔄 چندپسته', 'چندپسته', 'primary'),
]
PLAYER_POSITION_LABELS = {label: value for label, value, _style in PLAYER_POSITION_OPTIONS}
PLAYER_POSITION_VALUES = {value for _label, value, _style in PLAYER_POSITION_OPTIONS}

def parse_player_position(raw):
 value = str(raw or '').strip()
 if value in PLAYER_POSITION_LABELS:
  return PLAYER_POSITION_LABELS[value]
 if value in PLAYER_POSITION_VALUES:
  return value
 return None

def player_position_keyboard():
 buttons = [KeyboardButton(text=label, style=style)
            for label, _value, style in PLAYER_POSITION_OPTIONS]
 rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
 markup = ReplyKeyboardMarkup(
  keyboard=rows, resize_keyboard=True, one_time_keyboard=False,
  input_field_placeholder='پست بازیکن را انتخاب کنید…'
 )
 return with_cancel(markup)

def main_kb(is_owner=False):
 rows=[
  [_reply_button('آمار', '📰', 'primary'), _reply_button('قرارداد جدید', '🤝', 'success')],
  [_reply_button('فروش بازیکن', '⚽', 'primary'), _reply_button('بازار بازیکنان', '💵', 'success')],
 ]
 if is_owner:
  rows.append([_reply_button('پنل مدیریت', '📔', 'primary')])
 return ReplyKeyboardMarkup(keyboard=rows,resize_keyboard=True, input_field_placeholder='از منوی ربات استفاده کنید…')

def cancel_kb():
 return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text='❌ لغو عملیات', style='danger')]], resize_keyboard=True, input_field_placeholder='برای بازگشت، لغو عملیات را بزنید…')

def with_cancel(markup):
 if isinstance(markup, ReplyKeyboardMarkup):
  rows=[list(row) for row in markup.keyboard]
  rows.append([KeyboardButton(text='❌ لغو عملیات', style='danger')])
  return markup.model_copy(update={'keyboard': rows})
 return cancel_kb()

def admin_kb():
 return ReplyKeyboardMarkup(keyboard=[
  [_reply_button('افزودن تیم', '🏟', 'success'), _reply_button('افزودن مالک', '🤝', 'primary')],
  [KeyboardButton(text='✨ ایموجی پرمیوم', style='primary')],
  [KeyboardButton(text='🗑️ حذف تیم', style='danger'), KeyboardButton(text='➖ حذف مدیر تیم', style='danger')],
  [KeyboardButton(text='➖ حذف مالک', style='danger'), _reply_button('تیم‌ها', '🏟', 'primary')],
  [_reply_button('قراردادها', '📔', 'primary')],
  [KeyboardButton(text='🔙 منوی اصلی', style='primary')],
 ], resize_keyboard=True, input_field_placeholder='عملیات مدیریت را انتخاب کنید…')

def form(x, is_channel=False, finalized=False):
    player = html_escape(str(x['player'] or ''))
    position = html_escape(str(x['pos'] or ''))
    duration = html_escape(str(x['duration'] or ''))
    swap_player_raw = str(x['swap_player'] or '').strip()
    swap_player = html_escape(swap_player_raw)
    swap_cash = int(x['swap_cash'] or 0)

    # A finalized player-swap contract has its own channel-ready layout:
    # zero cash means a pure player-for-player swap; positive cash is shown
    # alongside the offered player rather than as a standalone transfer fee.
    if finalized and swap_player_raw:
        if swap_cash > 0:
            amount_text = f"{pe('💵')} مبلغ: {swap_cash:,} کا + طاق با {swap_player}"
        else:
            amount_text = f"{pe('💵')} مبلغ: طاق با {swap_player}"
        text = (
            "🎉 <b>قرارداد نهایی شد!</b>\n\n"
            "⚽ <b>جزئیات قرارداد</b>\n\n"
            f"🗣️ بازیکن اصلی: {player}\n"
            f"{pe('🎯')} پست بازیکن: {position}\n"
            f"✍️ تیم قبلی: {team_display(x['oldname'])}\n"
            f"{pe('🤝')} تیم جدید: {team_display(x['newname'])}\n"
            f"{amount_text}\n"
            f"{pe('🗓')} مدت قرارداد: {duration}"
        )
        return pe(text)

    amount_text = f"{pe('💵')} مبلغ: {int(x['amount'] or 0):,} کا"
    if swap_player_raw:
        amount_text += f" (طاق با {swap_player})"
    text = (
        f"⚽ <b>جزئیات قرارداد</b>\n\n"
        f"🗣️ بازیکن اصلی: {player}\n{pe('🎯')} پست بازیکن: {position}\n"
        f"✍️ تیم قبلی: {team_display(x['oldname'])}\n{pe('🤝')} تیم جدید: {team_display(x['newname'])}\n"
        f"{amount_text}\n{pe('🗓')} مدت قرارداد: {duration}"
    )
    if not is_channel and swap_player_raw:
        text += f"\n\n{pe('🤝')} <b>پیشنهاد بازیکن طاق</b>\n⚽️ بازیکن پیشنهادی: {swap_player}\n💰 مبلغ اضافه همراه طاق: {swap_cash:,} کا"
    return pe(text)

def sale_contract_form(player, old_team_name, new_team_name, amount, position=None):
    """Render a completed marketplace purchase as a contract-style announcement."""
    position_text = html_escape(str(position or 'ثبت نشده'))
    text = (
        "⚽ <b>جزئیات قرارداد</b>\n\n"
        f"🗣️ بازیکن اصلی: {html_escape(str(player or ''))}\n"
        f"{pe('🎯')} پست بازیکن: {position_text}\n"
        f"✍️ تیم قبلی: {team_display(old_team_name)}\n{pe('🤝')} تیم جدید: {team_display(new_team_name)}\n"
        f"{pe('💵')} مبلغ: {int(amount or 0):,} کا\n"
        f"{pe('🗓')} مدت قرارداد: ثبت نشده"
    )
    return pe(text)

def deal(i): return q('SELECT d.*,a.name oldname,a.tg oldtg,b.name newname,b.tg newtg FROM deals d JOIN teams a ON a.id=d.old JOIN teams b ON b.id=d.new WHERE d.id=?',(i,),True)


class S(StatesGroup): bulkteams=State(); team_search=State(); premium_team=State(); premium_id=State(); ownerid=State(); ownerremove=State(); remteamid=State(); remmanagerid=State(); source=State(); player=State(); pos=State(); dest=State(); amount=State(); duration=State(); edit=State(); swapname=State(); swapcash=State(); sale_player=State(); sale_position=State(); sale_price=State()

async def main():
 bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML)); dp=Dispatcher(storage=SQLiteFSMStorage(d))
 # Register the convenient Telegram command-menu entries shown beside the message box.
 # /admin remains visible for discoverability, while its handler enforces owner access.
 command_menu = [
  BotCommand(command='start', description='شروع و نمایش منوی اصلی'),
  BotCommand(command='admin', description='ورود به پنل مدیریت (فقط مالک)'),
 ]
 try:
  await bot.set_my_commands(command_menu, scope=BotCommandScopeDefault())
  await bot.set_my_commands(command_menu, scope=BotCommandScopeAllPrivateChats())
  logging.info('Telegram command menu registered: /start, /admin')
 except Exception:
  # A menu-registration failure must not prevent the bot from starting.
  logging.exception('Could not register Telegram command menu')

 @dp.message(F.chat.type != 'private')
 async def reject_group_messages(m: Message):
  await m.answer('🔒 برای حفظ حریم خصوصی، عملیات قرارداد و بازار فقط در گفت‌وگوی خصوصی ربات قابل انجام است.')

 @dp.callback_query(F.message.chat.type != 'private')
 async def reject_group_callbacks(c: CallbackQuery):
  await c.answer('🔒 این عملیات فقط در گفت‌وگوی خصوصی ربات قابل انجام است.', show_alert=True)

 @dp.message(Command('cancel'))
 @dp.message(F.text == '❌ لغو عملیات')
 async def cancel_flow(m: Message, state: FSMContext):
  await state.clear()
  await safe_answer(m, pe('✅ عملیات لغو شد و به منوی اصلی بازگشتید.'), reply_markup=main_kb(owner(m.from_user.id)))

 @dp.message(Command('testchannel'))
 async def testchannel_command(m: Message):
  await test_channel_for_owner(m)

 async def _verify_custom_emoji_batch(ids):
  # Query Telegram in batches; split a rejected batch to isolate invalid IDs.
  ids = [str(value) for value in ids]
  if not ids:
   return set(), set()
  try:
   stickers = await bot.get_custom_emoji_stickers(ids)
   valid = {str(sticker.custom_emoji_id) for sticker in stickers if getattr(sticker, 'custom_emoji_id', None)}
   return valid, set(ids) - valid
  except TelegramBadRequest as exc:
   message = str(exc).casefold()
   lookup_error = any(term in message for term in (
    'custom emoji', 'custom_emoji', 'emoji id', 'emoji_id', 'sticker not found',
    'sticker identifier', 'sticker_id_invalid', 'invalid sticker', 'stickers were not found',
    'wrong file identifier', 'file_id_invalid'
   ))
   if not lookup_error:
    raise
   if len(ids) == 1:
    return set(), {ids[0]}
   middle = len(ids) // 2
   left_valid, left_invalid = await _verify_custom_emoji_batch(ids[:middle])
   right_valid, right_invalid = await _verify_custom_emoji_batch(ids[middle:])
   return left_valid | right_valid, left_invalid | right_invalid

 @dp.message(Command('checkemojis'))
 async def check_emojis_command(m: Message):
  global INVALID_CUSTOM_EMOJI_IDS
  if not owner(m.from_user.id):
   return await safe_answer(m, '⛔️ این دستور فقط برای مالک ربات است.')
  team_items = [(name, str(emoji_id)) for name, emoji_id in TEAM_LOGOS.items()]
  common_items = [(f'آیکون رابط کاربری {emoji}', str(emoji_id)) for emoji, emoji_id in CUSTOM_EMOJIS.items()]
  all_ids = [emoji_id for _name, emoji_id in team_items + common_items]
  if len(all_ids) != len(set(all_ids)):
   return await safe_answer(m, '⚠️ شناسه‌های تکراری در تنظیمات پیدا شد؛ فایل premium_emojis.json را بررسی کنید.')
  await safe_answer(m, '🔎 بررسی شناسه‌های Premium از طریق سرور تلگرام آغاز شد…')
  try:
   valid_ids, invalid_ids = await _verify_custom_emoji_batch(all_ids)
   INVALID_CUSTOM_EMOJI_IDS = set(invalid_ids)
  except Exception:
   logging.exception('Telegram custom emoji ID verification failed')
   return await safe_answer(m, '⚠️ اتصال به سرویس بررسی ایموجی تلگرام ناموفق بود. لاگ ربات را بررسی کنید؛ هیچ شناسه‌ای تغییر داده نشد.')
  text = (
   f'🧾 نتیجه بررسی شناسه‌های Premium\n'
   f'✅ شناسه‌های معتبر: {len(valid_ids)} از {len(all_ids)}\n'
   f'❌ شناسه‌های نامعتبر/یافت‌نشده: {len(invalid_ids)}\n'
   f'🛠 فقط شناسه‌های نامعتبر غیرفعال شدند؛ باقی لوگوها فعال می‌مانند.'
  )
  await safe_answer(m, pe(text))
  if invalid_ids:
   invalid_lines = [f'• {html_escape(name)} — <code>{emoji_id}</code>'
                    for name, emoji_id in team_items + common_items if emoji_id in invalid_ids]
   for offset in range(0, len(invalid_lines), 35):
    await safe_answer(m, '\n'.join(invalid_lines[offset:offset + 35]))
  else:
   await safe_answer(m, '✅ همه شناسه‌ها در Telegram API پیدا شدند. این بررسی وجود شناسه را تأیید می‌کند؛ تطابق تصویری هر لوگو با نام باشگاه همچنان باید از روی خود تصویر/تلگرام کنترل شود.')

 @dp.message(Command('emojipreview'))
 async def emoji_preview_command(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, '⛔️ این دستور فقط برای مالک ربات است.')
  await safe_answer(m, pe('🖼 پیش‌نمایش لوگوهای باشگاه‌ها\nهر لوگو در ابتدای نام تیم خودش نمایش داده می‌شود. ترتیب مطابق فایل تنظیمات است.'))
  entries = list(TEAM_LOGOS)
  for offset in range(0, len(entries), 18):
   chunk = entries[offset:offset + 18]
   preview = '\n'.join(team_display(name) for name in chunk)
   await safe_answer(m, preview)

 @dp.message(Command('outboxstatus'))
 async def outbox_status(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  counts = {row['status']: row['n'] for row in q('SELECT status,COUNT(*) n FROM notification_outbox GROUP BY status')}
  text = '📨 <b>وضعیت اعلان‌ها</b>\n' + '\n'.join(
   f'{label}: {counts.get(key, 0)}' for key, label in (
    ('pending','در انتظار ارسال'), ('sending','در حال ارسال'), ('sent','ارسال‌شده'), ('failed','ناموفق نهایی'), ('cancelled','لغوشده به‌دلیل تغییر دسترسی')
   )
  )
  await safe_answer(m, pe(text))

 @dp.message(Command('retryoutbox'))
 async def retry_outbox(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این دستور فقط برای مالک ربات است.'))
  count = q("UPDATE notification_outbox SET status='pending',attempts=0,next_attempt_at=CURRENT_TIMESTAMP,last_error=NULL WHERE status='failed'")
  await safe_answer(m, pe(f'✅ {count} اعلان ناموفق دوباره در صف ارسال قرار گرفت.'))

 @dp.errors()
 async def on_error(event):
  exc = event.exception
  logging.error('Unhandled Telegram update error: %s', exc, exc_info=(type(exc), exc, exc.__traceback__))
  return True
 def _custom_emoji_rejected(exc):
  message = str(exc).casefold()
  return any(term in message for term in (
   'custom emoji', 'custom_emoji', 'premium emoji', 'emoji entity', 'tg-emoji',
   'custom emoji entities are not allowed', 'unsupported start tag'
  ))

 async def safe_answer(message, text, **kwargs):
  """Send text/keyboards with a reliable Premium-to-Unicode fallback chain."""
  global BOT_CUSTOM_EMOJI_STATE, BUTTON_CUSTOM_EMOJI_STATE
  rendered = pe(text)
  if BOT_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)

  reply_markup = kwargs.get('reply_markup')
  if BUTTON_CUSTOM_EMOJI_STATE is False and _markup_has_custom_icons(reply_markup):
   kwargs['reply_markup'] = _markup_with_fallback_icons(reply_markup)

  try:
   return await message.answer(rendered, **kwargs)
  except TelegramBadRequest as first_exc:
   retry_kwargs = dict(kwargs)
   current_markup = retry_kwargs.get('reply_markup')
   if _markup_has_custom_icons(current_markup) and (_button_feature_rejected(first_exc) or _custom_emoji_rejected(first_exc)):
    BUTTON_CUSTOM_EMOJI_STATE = False
    retry_kwargs['reply_markup'] = _markup_with_fallback_icons(current_markup)
    logging.warning('Telegram rejected Premium keyboard icons; retrying with Unicode icons: %s', first_exc)
   if '<tg-emoji' in rendered and _custom_emoji_rejected(first_exc):
    BOT_CUSTOM_EMOJI_STATE = False
   fallback_html = plain_emojis(rendered)
   try:
    result = await message.answer(fallback_html, **retry_kwargs)
    logging.warning('Message delivered with standard-emoji fallback: %s', first_exc)
    return result
   except TelegramBadRequest as second_exc:
    # Last attempt: plain text plus buttons without Premium icons/styles.
    if retry_kwargs.get('reply_markup') is not None:
     if _markup_has_custom_icons(retry_kwargs['reply_markup']):
      BUTTON_CUSTOM_EMOJI_STATE = False
     retry_kwargs['reply_markup'] = _markup_with_fallback_icons(
      retry_kwargs['reply_markup'], drop_styles=True
     )
    retry_kwargs['parse_mode'] = None
    fallback_text = plain_text_from_html(fallback_html)
    try:
     return await message.answer(fallback_text, **retry_kwargs)
    except Exception:
     logging.exception('Message could not be delivered after all fallback attempts (second Telegram error: %s)', second_exc)
     return None
   except Exception:
    logging.exception('Message could not be delivered with standard-emoji fallback')
    return None
  except Exception:
   logging.exception('Telegram message delivery failed for chat %s', getattr(getattr(message, 'chat', None), 'id', None))
   return None

 async def safe_edit_text(message, text, **kwargs):
  """Edit a message with the same Premium/Unicode fallback policy as safe_answer."""
  global BOT_CUSTOM_EMOJI_STATE, BUTTON_CUSTOM_EMOJI_STATE
  rendered = pe(text)
  if BOT_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)
  markup = kwargs.get('reply_markup')
  if BUTTON_CUSTOM_EMOJI_STATE is False and _markup_has_custom_icons(markup):
   kwargs['reply_markup'] = _markup_with_fallback_icons(markup)
  try:
   return await message.edit_text(rendered, **kwargs)
  except TelegramBadRequest as first_exc:
   if 'message is not modified' in str(first_exc).casefold():
    return message
   retry_kwargs = dict(kwargs)
   retry_markup = retry_kwargs.get('reply_markup')
   if _markup_has_custom_icons(retry_markup) and (_button_feature_rejected(first_exc) or _custom_emoji_rejected(first_exc)):
    BUTTON_CUSTOM_EMOJI_STATE = False
    retry_kwargs['reply_markup'] = _markup_with_fallback_icons(retry_markup)
   if '<tg-emoji' in rendered and _custom_emoji_rejected(first_exc):
    BOT_CUSTOM_EMOJI_STATE = False
   fallback_html = plain_emojis(rendered)
   try:
    return await message.edit_text(fallback_html, **retry_kwargs)
   except TelegramBadRequest as second_exc:
    retry_markup = retry_kwargs.get('reply_markup')
    if retry_markup is not None:
     if _markup_has_custom_icons(retry_markup):
      BUTTON_CUSTOM_EMOJI_STATE = False
     retry_kwargs['reply_markup'] = _markup_with_fallback_icons(retry_markup, drop_styles=True)
    retry_kwargs['parse_mode'] = None
    try:
     return await message.edit_text(plain_text_from_html(fallback_html), **retry_kwargs)
    except TelegramBadRequest as third_exc:
     if 'message is not modified' in str(third_exc).casefold():
      return message
     logging.warning('Could not edit message after fallback attempts: %s | %s', second_exc, third_exc)
     return None
    except Exception:
     logging.exception('Final plain-text edit fallback failed')
     return None
   except Exception:
    logging.exception('Unicode edit fallback failed after: %s', first_exc)
    return None
  except Exception:
   logging.exception('Could not edit Telegram message')
   return None

 async def send(uid, text, markup=None):
  global BOT_CUSTOM_EMOJI_STATE, BUTTON_CUSTOM_EMOJI_STATE
  rendered = pe(text)
  if BOT_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)
  if BUTTON_CUSTOM_EMOJI_STATE is False and _markup_has_custom_icons(markup):
   markup = _markup_with_fallback_icons(markup)
  try:
   await bot.send_message(uid, rendered, reply_markup=markup)
   return True
  except TelegramBadRequest as first_exc:
   retry_markup = markup
   if _markup_has_custom_icons(retry_markup) and (_button_feature_rejected(first_exc) or _custom_emoji_rejected(first_exc)):
    BUTTON_CUSTOM_EMOJI_STATE = False
    retry_markup = _markup_with_fallback_icons(retry_markup)
    logging.warning('Telegram rejected Premium keyboard icons for %s; using Unicode fallback: %s', uid, first_exc)
   if '<tg-emoji' in rendered and _custom_emoji_rejected(first_exc):
    BOT_CUSTOM_EMOJI_STATE = False
   fallback_html = plain_emojis(rendered)
   try:
    await bot.send_message(uid, fallback_html, reply_markup=retry_markup)
    logging.warning('Sent standard-emoji fallback to Telegram user %s', uid)
    return True
   except TelegramBadRequest as second_exc:
    if retry_markup is not None:
     if _markup_has_custom_icons(retry_markup):
      BUTTON_CUSTOM_EMOJI_STATE = False
     retry_markup = _markup_with_fallback_icons(retry_markup, drop_styles=True)
    try:
     await bot.send_message(uid, plain_text_from_html(fallback_html), reply_markup=retry_markup, parse_mode=None)
     logging.warning('Sent plain-text/keyboard fallback to Telegram user %s (second error: %s)', uid, second_exc)
     return True
    except Exception:
     logging.exception('Fallback send failed for Telegram user %s', uid)
     return False
   except Exception:
    logging.exception('Fallback send failed for Telegram user %s', uid)
    return False
  except Exception:
   logging.exception('Failed to send Telegram message to %s', uid)
   return False

 async def _channel_direct(text, target=None):
  global CHANNEL_CUSTOM_EMOJI_STATE
  chat_target = target if target not in (None, '') else CHANNEL
  if not chat_target:
   logging.error('CHANNEL_ID is empty; channel announcement skipped')
   return None
  if isinstance(chat_target, str) and re.fullmatch(r'-?\d+', chat_target.strip()):
   chat_target = int(chat_target.strip())
  rendered = pe(text)
  if CHANNEL_CUSTOM_EMOJI_STATE is False:
   # In channel posts, unsupported Premium emoji must disappear entirely;
   # do not expose their Unicode fallback glyphs.
   rendered = re.sub(r'<tg-emoji\b[^>]*>.*?</tg-emoji>', '', rendered, flags=re.I | re.S)
  try:
   return await bot.send_message(chat_target, rendered)
  except TelegramBadRequest as exc:
   if '<tg-emoji' in rendered and _custom_emoji_rejected(exc):
    CHANNEL_CUSTOM_EMOJI_STATE = False
    no_custom_glyphs = re.sub(r'<tg-emoji\b[^>]*>.*?</tg-emoji>', '', rendered, flags=re.I | re.S)
    try:
     logging.warning('Telegram rejected Premium emoji in channel; retrying without those glyphs: %s', exc)
     return await bot.send_message(chat_target, no_custom_glyphs)
    except Exception:
     logging.exception('Channel post failed after removing unsupported Premium emoji')
     return None
   try:
    return await bot.send_message(chat_target, plain_text_from_html(rendered), parse_mode=None)
   except Exception:
    logging.exception('Channel post failed after formatting fallback')
    return None
  except Exception:
   logging.exception('Channel post failed. Check CHANNEL_ID and bot Post Messages permission.')
   return None

 OUTBOX_IN_FLIGHT = set()

 async def _process_outbox_id_impl(outbox_id):
  claimed = q("UPDATE notification_outbox SET status='sending',next_attempt_at=datetime('now','+5 minutes') WHERE id=? AND status='pending' AND next_attempt_at<=CURRENT_TIMESTAMP", (outbox_id,))
  if claimed != 1:
   return False
  row = q('SELECT * FROM notification_outbox WHERE id=? AND status=\'sending\'', (outbox_id,), True)
  if not row:
   return False
  if row['target_type'] == 'chat':
   try:
    target_uid = int(row['target_id'])
   except (TypeError, ValueError):
    target_uid = 0
   if row['related_team_id'] is not None:
    still_authorized = bool(q(
     'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id '
     'WHERE tm.team_id=? AND tm.tg=? AND t.active=1',
     (row['related_team_id'], target_uid), True
    ))
   else:
    still_authorized = owner(target_uid) or bool(q(
     'SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.tg=? AND t.active=1',
     (target_uid,), True
    ))
   if not still_authorized:
    q("UPDATE notification_outbox SET status='cancelled',sent_at=CURRENT_TIMESTAMP,last_error='Recipient no longer has active access' WHERE id=? AND status='sending'", (outbox_id,))
    return True
  try:
   if row['target_type'] == 'channel':
    if row['related_listing_id']:
     listing_state = q('SELECT status FROM player_listings WHERE id=?', (row['related_listing_id'],), True)
     if not listing_state or listing_state['status'] in ('sold', 'cancelled'):
      q("UPDATE notification_outbox SET status='cancelled',sent_at=NULL,last_error='Skipped closed listing announcement' WHERE id=?", (outbox_id,))
      return True
    sent_message = await _channel_direct(row['body'], row['target_id'])
    success = sent_message is not None
   else:
    markup = None
    if row['markup_json']:
     try:
      markup = InlineKeyboardMarkup.model_validate_json(row['markup_json'])
     except Exception:
      logging.exception('Invalid persisted keyboard in outbox row %s', outbox_id)
    success = await send(int(row['target_id']), row['body'], markup)
    sent_message = None
   if success:
    q("UPDATE notification_outbox SET status='sent',sent_at=CURRENT_TIMESTAMP,last_error=NULL WHERE id=? AND status='sending'", (outbox_id,))
    if sent_message and row['related_listing_id']:
     q('UPDATE player_listings SET channel_chat_id=?,channel_message_id=? WHERE id=?',
       (str(sent_message.chat.id), sent_message.message_id, row['related_listing_id']))
    return True
   attempts = int(row['attempts'] or 0) + 1
   delay = min(3600, 15 * (2 ** min(attempts, 8)))
   status = 'failed' if attempts >= 12 else 'pending'
   q('UPDATE notification_outbox SET attempts=?,status=?,last_error=?,next_attempt_at=datetime(\'now\',?) WHERE id=?',
     (attempts, status, 'Delivery failed; see application log', f'+{delay} seconds', outbox_id))
   return False
  except Exception as exc:
   logging.exception('Outbox delivery failed for row %s', outbox_id)
   attempts = int(row['attempts'] or 0) + 1
   delay = min(3600, 15 * (2 ** min(attempts, 8)))
   status = 'failed' if attempts >= 12 else 'pending'
   q('UPDATE notification_outbox SET attempts=?,status=?,last_error=?,next_attempt_at=datetime(\'now\',?) WHERE id=?',
     (attempts, status, str(exc)[:500], f'+{delay} seconds', outbox_id))
   return False

 async def _process_outbox_id(outbox_id):
  # Avoid reclaiming a notification while the same process is awaiting Telegram.
  if outbox_id in OUTBOX_IN_FLIGHT:
   return False
  OUTBOX_IN_FLIGHT.add(outbox_id)
  try:
   return await _process_outbox_id_impl(outbox_id)
  finally:
   OUTBOX_IN_FLIGHT.discard(outbox_id)

 async def _enqueue_and_try(target_type, target_id, text, related_listing_id=None):
  try:
   row_id = store.enqueue(target_type, str(target_id), text, related_listing_id)
  except Exception:
   logging.exception('Could not persist notification in outbox')
   return False
  return await _process_outbox_id(row_id)

 async def send_queued(uid, text, markup=None, related_team_id=None):
  try:
   markup_json = markup.model_dump_json() if markup is not None else None
   row_id = store.enqueue(
    'chat', uid, text, markup_json=markup_json, related_team_id=related_team_id
   )
   return await _process_outbox_id(row_id)
  except Exception:
   logging.exception('Could not queue notification for Telegram user %s', uid)
   return False

 async def send_team(team_id, text, markup=None):
  # Each manager notification is persisted before attempting Telegram delivery.
  ids = manager_ids(team_id)
  if not ids:
   logging.error('Team %s has no active managers; notification not queued', team_id)
   return 0
  queued = 0
  for manager_id in ids:
   try:
    markup_json = markup.model_dump_json() if markup is not None else None
    row_id = store.enqueue(
     'chat', manager_id, text, markup_json=markup_json, related_team_id=team_id
    )
    queued += 1
    await _process_outbox_id(row_id)
   except Exception:
    logging.exception('Could not queue manager notification for %s', manager_id)
  return queued

 async def channel(text, related_listing_id=None):
  if not CHANNEL:
   logging.error('CHANNEL_ID is empty; channel announcement skipped')
   return False
  ok = await _enqueue_and_try('channel', CHANNEL, text, related_listing_id)
  if not ok:
   logging.warning('Channel announcement is persisted in outbox and will be retried')
  return ok

 async def outbox_worker():
  while True:
   try:
    expired = q(
     "SELECT id FROM notification_outbox WHERE status='sending' AND next_attempt_at<=CURRENT_TIMESTAMP"
    )
    for stale in expired:
     if stale['id'] not in OUTBOX_IN_FLIGHT:
      q(
       "UPDATE notification_outbox SET status='pending',next_attempt_at=CURRENT_TIMESTAMP "
       "WHERE id=? AND status='sending' AND next_attempt_at<=CURRENT_TIMESTAMP",
       (stale['id'],),
      )
    rows = q("SELECT id FROM notification_outbox WHERE status='pending' AND next_attempt_at<=CURRENT_TIMESTAMP ORDER BY id LIMIT 20")
    for row in rows:
     await _process_outbox_id(row['id'])
   except asyncio.CancelledError:
    raise
   except Exception:
    logging.exception('Notification outbox worker failed')
   await asyncio.sleep(10)

 async def edit_listing_channel(listing, status_label, replacement_text=None):
  global CHANNEL_CUSTOM_EMOJI_STATE
  message_id = listing['channel_message_id'] if 'channel_message_id' in listing.keys() else None
  chat_id = listing['channel_chat_id'] if 'channel_chat_id' in listing.keys() else None
  status_text = replacement_text or f"ℹ️ <b>وضعیت آگهی</b>\nبازیکن: {html_escape(listing['player'])}\nوضعیت: {status_label}"
  if not message_id or not chat_id:
   # The original ad may still be queued (or may have been skipped because the
   # listing was closed before publication). Do not post an orphan "status"
   # message when there is no original channel post to correct.
   logging.info('No published channel message exists for listing %s; skipping status-only post', listing['id'])
   return False
  target_chat = int(chat_id) if str(chat_id).lstrip('-').isdigit() else chat_id
  rendered = pe(status_text)
  if CHANNEL_CUSTOM_EMOJI_STATE is False:
   rendered = plain_emojis(rendered)
  try:
   await bot.edit_message_text(rendered, chat_id=target_chat, message_id=message_id)
   return True
  except TelegramBadRequest as exc:
   if 'message is not modified' in str(exc).casefold():
    return True
   if '<tg-emoji' in rendered:
    if _custom_emoji_rejected(exc):
     CHANNEL_CUSTOM_EMOJI_STATE = False
    rendered = plain_emojis(rendered)
    try:
     await bot.edit_message_text(rendered, chat_id=target_chat, message_id=message_id)
     return True
    except TelegramBadRequest as second_exc:
     if 'message is not modified' in str(second_exc).casefold():
      return True
     logging.warning('Premium emoji fallback edit failed for listing %s: %s', listing['id'], second_exc)
    except Exception:
     logging.exception('Premium emoji fallback edit crashed for listing %s', listing['id'])
   logging.exception('Could not edit channel listing post %s; publishing a correction instead', listing['id'])
   await channel(status_text)
   return False
  except Exception:
   logging.exception('Could not edit channel listing post %s; publishing a correction instead', listing['id'])
   await channel(status_text)
   return False
 async def verify_channel_access():
  if not CHANNEL:
   logging.warning('CHANNEL_ID is not configured. Channel announcements are disabled.')
   return
  try:
   chat = await bot.get_chat(CHANNEL)
   me = await bot.get_me()
   member = await bot.get_chat_member(chat.id, me.id)
   logging.info('Configured channel resolved: id=%s title=%s bot_status=%s', chat.id, chat.title, member.status)
   if member.status not in ('administrator', 'creator'):
    logging.error('Bot is not an administrator in channel %s (status=%s). Promote it to administrator.', chat.id, member.status)
   elif getattr(member, 'can_post_messages', True) is False:
    logging.error('Bot is an administrator but can_post_messages is disabled for channel %s.', chat.id)
  except Exception:
   logging.exception('Could not verify CHANNEL_ID=%s. Use the channel numeric ID (usually -100...) or @publicchannel, and add the bot as administrator with Post Messages permission.', CHANNEL)

 async def test_channel_for_owner(message: Message):
  if not owner(message.from_user.id):
   return await message.answer('⛔️ این دستور فقط برای مالک ربات است.')
  ok = await channel('✅ <b>تست اتصال کانال</b>\nاگر این پیام را می‌بینید، ارسال پیام کانال فعال است.')
  if ok:
   await message.answer('✅ پیام آزمایشی با موفقیت به کانال ارسال شد.')
  else:
   await message.answer('❌ ارسال پیام به کانال ناموفق بود. لاگ Render را بررسی کنید؛ معمولاً شناسه کانال یا دسترسی ادمین بات مشکل دارد.')
 async def show_marketplace(message: Message, offset=0, edit=False):
  buyer_team = team(message.from_user.id)
  if not allowed(message.from_user.id):
   return await safe_answer(message, pe('⛔ دسترسی شما در سامانه ثبت نشده است.'))
  page_size = 6
  total = q("SELECT COUNT(*) n FROM player_listings l JOIN teams t ON t.id=l.seller_team WHERE l.status='active' AND t.active=1", one=True)['n']
  offset = max(0, min(int(offset), max(0, ((total - 1) // page_size) * page_size)))
  listings = q(
   "SELECT l.*, t.name seller_name FROM player_listings l JOIN teams t ON t.id=l.seller_team "
   "WHERE l.status='active' AND t.active=1 ORDER BY l.id DESC LIMIT ? OFFSET ?",
   (page_size, offset)
  )
  if not listings:
   text = '💵 در حال حاضر هیچ بازیکنی برای فروش ثبت نشده است.'
   if edit:
    try: await message.edit_text(text, reply_markup=None)
    except Exception: await safe_answer(message, text)
   else:
    await safe_answer(message, text)
   return
  blocks=[]
  rows=[]
  for listing in listings:
   player_name = html_escape(listing['player'])
   team_name = team_display(listing['seller_name'])
   blocks.append(
    f"🏷️ <b>آگهی فروش</b>\n⚽ بازیکن: {player_name}\n"
    f"🎯 پست بازیکن: {html_escape(str(listing['position'] or 'ثبت نشده'))}\n"
    f"🏟️ تیم فروشنده: {team_name}\n💵 قیمت پیشنهادی: {listing['price']:,} کا"
   )
   if buyer_team and buyer_team['id'] == listing['seller_team']:
    rows.append([inline_button('🗑️ حذف آگهی', callback_data=f"market:remove:{listing['id']}", style='danger')])
   elif buyer_team:
    rows.append([inline_button('🤝 درخواست خرید', callback_data=f"market:buy:{listing['id']}", style='success')])
  pages=[]
  if offset > 0:
   pages.append(inline_button('⬅️ قبلی', callback_data=f'market:page:{max(0, offset-page_size)}', style='primary'))
  if offset + page_size < total:
   pages.append(inline_button('بعدی ➡️', callback_data=f'market:page:{offset+page_size}', style='primary'))
  if pages:
   rows.append(pages)
  markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
  text = '💵 <b>بازار بازیکنان</b>\n<b>بازیکنان موجود برای فروش</b>\n\n' + '\n\n──────────\n\n'.join(blocks) + f"\n\nصفحه {offset//page_size+1} از {max(1,(total+page_size-1)//page_size)}"
  if edit:
   result = await safe_edit_text(message, text, reply_markup=markup)
   if result is None:
    await safe_answer(message, text, reply_markup=markup)
  else:
   await safe_answer(message, text, reply_markup=markup)

 def build_turn_notification(i):
  x = deal(i)
  if not x:
   raise ValueError(f'قرارداد {i} پیدا نشد')
  markup = InlineKeyboardMarkup(inline_keyboard=[
   [inline_button('✅ تأیید قرارداد', callback_data=f'deal:accept:{i}', style='success')],
   [inline_button('💵 ویرایش مبلغ', callback_data=f'deal:edit:{i}', style='primary'), inline_button('🤝 پیشنهاد طاق', callback_data=f'deal:swap:{i}', style='primary')],
   [inline_button('❌ لغو قرارداد', callback_data=f'deal:cancel:{i}', style='danger')],
  ])
  text = '📩 پیشنهاد قرارداد برای بررسی شماست!\n\n' + form(x)
  return text, markup

 def deal_notification_payload(i):
  text, markup = build_turn_notification(i)
  return text, markup.model_dump_json()

 def build_purchase_notification_payload(listing):
  """Rebuild the actionable approval card for the seller's current managers."""
  buyer_row = q('SELECT name FROM teams WHERE id=? AND active=1', (listing.get('buyer_team'),), True)
  buyer_name = html_escape(buyer_row['name'] if buyer_row else 'تیم خریدار')
  listing_id = int(listing['id'])
  token = str(listing.get('request_token') or '')
  if not re.fullmatch(r'[A-Fa-f0-9]{16,64}', token):
   raise ValueError('توکن درخواست خرید برای بازسازی اعلان معتبر نیست')
  keyboard = InlineKeyboardMarkup(inline_keyboard=[[
   inline_button('✅ تأیید خرید', callback_data=f'market:approve:{listing_id}:{token}', style='success'),
   inline_button('❌ رد خرید', callback_data=f'market:reject:{listing_id}:{token}', style='danger'),
  ]])
  body = (
   f'🛒 <b>درخواست خرید بازیکن</b>\n\n⚽ بازیکن: {html_escape(str(listing.get("player") or ""))}\n'
   f'🏟️ تیم خریدار: {buyer_name}\n💵 قیمت آگهی: {int(listing.get("price") or 0):,} کا\n'
   'برای نهایی‌شدن انتقال، درخواست را تأیید یا رد کنید.'
  )
  return body, keyboard.model_dump_json()

 @dp.message(CommandStart())
 async def start(m: Message, state: FSMContext):
  s=state
  await s.clear()
  uid=m.from_user.id
  if not allowed(uid) and m.from_user.username:
   pending=q('SELECT name FROM pending_teams WHERE lower(username)=lower(?)',(m.from_user.username,),True)
   if pending:
    try:
     store.add_team_with_manager(pending['name'], uid)
     q('DELETE FROM pending_teams WHERE lower(username)=lower(?)', (m.from_user.username,))
     await safe_answer(m, pe(f'✅ ثبت‌نام شما به‌عنوان مدیر تیم «{team_display(pending["name"])}» تکمیل شد.\n⚽ اکنون می‌توانید قراردادهای تیم خود را ثبت و پیگیری کنید.'), reply_markup=main_kb(False))
    except (sqlite3.IntegrityError, ValueError) as exc:
     logging.warning('Pending manager registration rejected for %s: %s', uid, exc)
     await safe_answer(m, pe('⚠️ ثبت خودکار انجام نشد؛ این حساب قبلاً به تیم دیگری متصل است یا نام تیم تکراری است. با مالک ربات تماس بگیرید.'), reply_markup=main_kb(False))
    return
  if not allowed(uid): return await safe_answer(m, pe('⛔️ دسترسی شما در سامانه ثبت نشده است. لطفاً برای بررسی و دریافت دسترسی با مالک ربات تماس بگیرید.'),reply_markup=main_kb(False))
  await safe_answer(m, pe('⚽ به بازار نقل‌وانتقالات خوش آمدید.\nلطفاً یکی از گزینه‌های موجود در منوی ربات را انتخاب فرمایید.'),reply_markup=main_kb(owner(uid)))
 
 @dp.message(Command('admin'))
 async def admin_command(m: Message, state: FSMContext):
  s=state
  await s.clear()
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ شما مجاز به دسترسی به پنل مدیریت نیستید. این بخش صرفاً برای مالکین ربات در دسترس است.'),reply_markup=main_kb(False))
  await safe_answer(m, pe('📔 پنل مدیریت\n📌 لطفاً یکی از گزینه‌های صفحه‌کلید را انتخاب فرمایید.'),reply_markup=admin_kb())

 @dp.message(StateFilter(None), F.text.in_({'پنل مدیریت', '👑 پنل مدیریت', '📔 پنل مدیریت'}))
 async def owner_panel_button(m: Message, state: FSMContext):
  await state.clear()
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به پنل مدیریت ندارید.'))
  await safe_answer(m, pe('📔 پنل مدیریت ربات'), reply_markup=admin_kb())

 @dp.message(StateFilter(None), F.text=='🚀 شروع')
 async def menu_start(m: Message):
  if not allowed(m.from_user.id): return await safe_answer(m, pe('⛔️ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe('⚽ 📌 لطفاً عملیات موردنظر را از فهرست زیر انتخاب فرمایید.'),reply_markup=main_kb(owner(m.from_user.id)))

 @dp.message(StateFilter(None), F.text.in_({'آمار', '📊 آمار', '📰 آمار'}))
 async def menu_stats(m: Message):
  if not allowed(m.from_user.id): return await safe_answer(m, pe('⛔️ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe(f"📰 آمار\n📊 تیم‌ها: {q('SELECT COUNT(*) n FROM teams WHERE active=1',one=True)['n']}\n🤝 قراردادهای نهایی: {q('SELECT COUNT(*) n FROM deals WHERE status=\"completed\"',one=True)['n']}"))

 @dp.message(StateFilter(None), F.text.in_({'فروش بازیکن', 'فروش بازیکن تیم', 'Sell Team Player', '⚽ فروش بازیکن'}))
 @dp.message(Command('sellplayer'))
 async def sell_player_start(m: Message, state: FSMContext):
  seller = team(m.from_user.id)
  if not seller:
   return await safe_answer(m, pe('⛔️ فقط مدیران تیم‌های ثبت‌شده می‌توانند بازیکن برای فروش ثبت کنند.'))
  await state.clear()
  await state.update_data(seller_team=seller['id'])
  await state.set_state(S.sale_player)
  await safe_answer(m, pe(f'🏟️ تیم فروشنده: {team_display(seller["name"])}\n⚽️ نام بازیکن را وارد کنید. مالکیت این نام هنگام ثبت آگهی برای تیم شما ثبت می‌شود و انتقال فقط با تأیید انجام خواهد شد.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(S.sale_player)
 async def sale_player_name(m: Message, state: FSMContext):
  if (m.text or '').strip() == '/cancel':
   await state.clear()
   return await safe_answer(m, pe('✅ ثبت آگهی لغو شد.'), reply_markup=main_kb())
  name = (m.text or '').strip()
  if not name or len(name) > 100 or '\n' in name:
   return await safe_answer(m, pe('⚠️ نام بازیکن باید بین ۱ تا ۱۰۰ نویسه و در یک خط باشد.'))
  key = player_key(name)
  data = await state.get_data()
  seller_team = data.get('seller_team')
  seller = q('SELECT id FROM teams WHERE id=? AND active=1', (seller_team,), True)
  if not seller or not q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (seller_team, m.from_user.id), True):
   await state.clear()
   return await safe_answer(m, pe('⛔️ دسترسی فروش این بازیکن برای حساب شما تأیید نشد.'), reply_markup=main_kb())
  current_owner = q('SELECT team_id FROM player_ownership WHERE player_key=?', (key,), True)
  if current_owner and current_owner['team_id'] != seller_team:
   return await safe_answer(m, pe('⛔️ این نام بازیکن در سامانه به تیم دیگری تعلق دارد.'))
  active_listing = q("SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')", (key,), True)
  if active_listing:
   return await safe_answer(m, pe(f'⚠️ این بازیکن هم‌اکنون در آگهی شماره {active_listing["id"]} برای فروش یا در انتظار خرید است.'))
  await state.update_data(sale_player=name, sale_player_key=key)
  await state.set_state(S.sale_position)
  await safe_answer(
   m,
   pe('🎯 پست بازیکن را از دکمه‌های رنگی پایین صفحه انتخاب کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'),
   reply_markup=player_position_keyboard(),
  )

 @dp.message(S.sale_position)
 async def sale_player_position(m: Message, state: FSMContext):
  position = parse_player_position(m.text)
  if not position:
   return await safe_answer(
    m, pe('⚠️ لطفاً پست بازیکن را از دکمه‌های رنگی پایین صفحه انتخاب کنید.'),
    reply_markup=player_position_keyboard(),
   )
  await state.update_data(sale_position=position)
  await state.set_state(S.sale_price)
  await safe_answer(
   m,
   pe('💵 قیمت فروش را به عدد وارد کنید (به کا).\n\nبرای مثال: 15000\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'),
   reply_markup=cancel_kb(),
  )

 @dp.message(S.sale_price)
 async def sale_player_price(m: Message, state: FSMContext):
  data = await state.get_data()
  if (m.text or '').strip() == '/cancel':
   await state.clear()
   return await safe_answer(m, pe('✅ ثبت آگهی لغو شد.'), reply_markup=main_kb())
  try:
   price = parse_bounded_int(m.text, minimum=1, maximum=999_999_999_999)
  except ValueError:
   return await safe_answer(m, pe('⚠️ قیمت باید عددی مثبت و حداکثر ۱۲ رقم باشد.'))
  seller_team = data.get('seller_team')
  name = data.get('sale_player')
  seller = q('SELECT id,name FROM teams WHERE id=? AND active=1', (seller_team,), True)
  if not seller or not name or not q('SELECT 1 FROM team_managers WHERE team_id=? AND tg=?', (seller_team, m.from_user.id), True):
   await state.clear()
   return await safe_answer(m, pe('⛔️ اطلاعات فروش معتبر نیست یا دسترسی شما تغییر کرده است.'), reply_markup=main_kb())
  try:
   position = parse_player_position(data.get('sale_position'))
   if not position:
    await state.clear()
    return await safe_answer(m, pe('⚠️ پست بازیکن ثبت نشده است؛ آگهی را دوباره آغاز کنید.'), reply_markup=main_kb(owner(m.from_user.id)))
   channel_announcement = (
    f'🟢 <b>بازیکن جدید برای فروش</b>\n\n⚽ بازیکن: {html_escape(name)}\n'
    f'🎯 پست بازیکن: {html_escape(position)}\n'
    f'🏟️ تیم فروشنده: {team_display(seller["name"])}\n💵 قیمت پیشنهادی: {price:,} کا'
   )
   listing_result = store.create_listing(
    name, seller_team, price, m.from_user.id, position=position,
    channel_target=str(CHANNEL) if CHANNEL else None,
    channel_announcement=channel_announcement if CHANNEL else None,
   )
   listing_id = listing_result['listing_id']
  except ValueError as exc:
   return await safe_answer(m, pe(f'⚠️ {html_escape(str(exc))}'))
  except Exception:
   logging.exception('Failed to create player listing')
   return await safe_answer(m, pe('⚠️ هنگام ثبت آگهی خطایی رخ داد؛ لطفاً دوباره تلاش کنید.'))
  await state.clear()
  await safe_answer(m, pe(f'✅ آگهی فروش بازیکن «{html_escape(name)}» با قیمت {price:,} کا ثبت شد.'), reply_markup=main_kb(owner(m.from_user.id)))
  if listing_result.get('channel_outbox_id'):
   await _process_outbox_id(listing_result['channel_outbox_id'])

 @dp.message(StateFilter(None), F.text.in_({'بازار بازیکنان', 'بازیکنان برای فروش', 'Players for Sale', '💵 بازار بازیکنان'}))
 @dp.message(Command('market'))
 async def marketplace(m: Message):
  await show_marketplace(m)

 @dp.callback_query(F.data.startswith('market:page:'))
 async def market_page(c: CallbackQuery):
  if not allowed(c.from_user.id):
   return await c.answer('⛔️ دسترسی شما ثبت نشده است.', show_alert=True)
  try: offset = parse_bounded_int(c.data.rsplit(':',1)[1], minimum=0, maximum=10**9)
  except ValueError: return await c.answer('شماره صفحه نامعتبر است.', show_alert=True)
  await show_marketplace(c.message, offset=offset, edit=True)
  await c.answer()

 @dp.message(Command('id'))
 async def getid(m: Message):
  if owner(m.from_user.id): await m.answer(f'👑 آیدی عددی مالک: <code>{m.from_user.id}</code>')
  else: await safe_answer(m, pe('این دستور مخصوص مالک ربات است.'))

 @dp.callback_query(F.data=='adm:addteam')
 async def adm_addteam(c: CallbackQuery, state: FSMContext):
  s=state
  if not owner(c.from_user.id): return await c.answer('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.',show_alert=True)
  await s.clear()
  await s.set_state(S.bulkteams)
  await safe_answer(c.message, pe('🏟️ اطلاعات تیم جدید را ارسال کنید.\n\nقالب هر خط: [ایموجی اختیاری] نام تیم: آیدی عددی مدیر یا @username\n\nنمونه: ⚽️ رئال مادرید: 123456789\n\nایموجی ابتدای نام تیم نیز ذخیره می‌شود.\n\nبرای ثبت با نام کاربری، مدیر باید ابتدا ربات را /start کند.\nبرای بازگشت، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())
  await c.answer()

 @dp.message(StateFilter(None), F.text.in_({'قرارداد جدید', '📝 قرارداد جدید', '🤝 قرارداد جدید'}))
 @dp.message(Command('newcontract'))
 async def new(m: Message, state: FSMContext):
  s=state
  await s.clear()
  t=team(m.from_user.id)
  if t:
   old_id=t['id']
  elif owner(m.from_user.id):
   teams=q('SELECT id,name FROM teams WHERE active=1 ORDER BY name')
   if not teams:
    return await safe_answer(m, pe('⚠️ هنوز تیم فعالی ثبت نشده است. ابتدا از پنل مدیریت، تیم‌ها را ثبت کنید.'),reply_markup=admin_kb())
   await s.set_state(S.source)
   return await safe_answer(m, pe('🤝 ابتدا تیم مبدأ قرارداد را انتخاب کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید:'),reply_markup=with_cancel(team_keyboard_markup(teams)))
  else:
   return await safe_answer(m, pe('⛔️ برای ثبت قرارداد، حساب شما باید به‌عنوان مدیر یک تیم فعال ثبت شده باشد.'))
  destinations=q('SELECT id FROM teams WHERE active=1 AND id<>?',(old_id,))
  if not destinations:return await safe_answer(m, pe('⚠️ برای ثبت قرارداد، دست‌کم یک تیم مقصد فعال باید در سامانه وجود داشته باشد.'))
  await s.update_data(old=old_id); await s.set_state(S.player); await safe_answer(m, pe(f'🤝 ثبت قرارداد جدید\n🏟️ تیم مبدأ: {team_display(t["name"])}\n⚽️ لطفاً نام بازیکن را وارد کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(S.source)
 async def choose_source(m: Message, state: FSMContext):
  s=state
  if (m.text or '').strip() == '🔎 جست‌وجو':
   await s.update_data(team_search_return=await s.get_state())
   await s.set_state(S.team_search)
   return await safe_answer(m, pe('🔎 نام تیم موردنظر را وارد کنید:'), reply_markup=cancel_kb())
  name=clean_input(m.text or '')
  selected=find_active_team_by_display(name)
  if not selected:
   return await safe_answer(m, pe('⚠️ لطفاً تیم مبدأ را از فهرست نمایش‌داده‌شده انتخاب کنید.'))
  destinations=q('SELECT id FROM teams WHERE active=1 AND id<>?',(selected['id'],))
  if not destinations:
   await s.clear()
   return await safe_answer(m, pe('⚠️ تیم مقصد فعالی وجود ندارد؛ ابتدا تیم دیگری ثبت کنید.'),reply_markup=admin_kb())
  await s.update_data(old=selected['id']); await s.set_state(S.player)
  await safe_answer(m, pe(f'🏟️ تیم مبدأ انتخاب‌شده: {team_display(selected["name"])}\n⚽️ لطفاً نام بازیکن را وارد کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'),reply_markup=cancel_kb())

 @dp.message(StateFilter(None), F.text.in_({'افزودن تیم', '➕ افزودن تیم', '🏟 افزودن تیم'}))
 @dp.message(Command('addteam'))
 async def admin_addteam_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این عملیات صرفاً برای مالکین ربات امکان‌پذیر است.'))
  await s.clear()
  await s.set_state(S.bulkteams)
  await safe_answer(m, pe('🏟️ اطلاعات تیم جدید را ارسال کنید.\n\nقالب هر خط: [ایموجی اختیاری] نام تیم: آیدی عددی مدیر یا @username\n\nنمونه: ⚽️ رئال مادرید: 123456789\n\nایموجی ابتدای نام تیم نیز ذخیره می‌شود.\n\nبرای ثبت با نام کاربری، مدیر باید ابتدا ربات را /start کند.\nبرای بازگشت، «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(StateFilter(None), F.text.in_({'افزودن مالک', '👑 افزودن مالک', '🤝 افزودن مالک'}))
 @dp.message(Command('addowner'))
 async def admin_addowner_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این عملیات صرفاً برای مالکین ربات امکان‌پذیر است.'))
  await s.clear()
  await s.set_state(S.ownerid)
  await safe_answer(m, pe('🤝 آیدی عددی مالک جدید را ارسال کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(StateFilter(None), F.text.in_({'منوی اصلی', '🔙 منوی اصلی'}))
 async def admin_back_button(m: Message, state: FSMContext):
  s=state
  await s.clear()
  if not allowed(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe('⚽ به منوی اصلی بازگشتید.'), reply_markup=main_kb(owner(m.from_user.id)))

 def chunk_message_lines(header, lines, limit=3500):
  chunks = []
  current = header
  for line in lines:
   candidate = current + ('\n' if current else '') + line
   if len(candidate) > limit and current:
    chunks.append(current)
    current = line
   else:
    current = candidate
  if current:
   chunks.append(current)
  return chunks or [header]

 def build_team_deal_cancellation_notices(team_id, reason):
  rows = q(
   "SELECT d.*,a.name oldname,b.name newname,a.tg oldtg,b.tg newtg "
   "FROM deals d JOIN teams a ON a.id=d.old JOIN teams b ON b.id=d.new "
   "WHERE (d.old=? OR d.new=?) AND d.status IN ('pending','counter','confirming')",
   (team_id, team_id),
  )
  notices = {}
  for row in rows:
   other_team_id = row['new'] if row['old'] == team_id else row['old']
   form_text = form(row, is_channel=True)
   reason_text = html_escape(reason)
   notices[int(row['id'])] = {
    'channel_body': f'❌ <b>قرارداد لغو شد</b>\nعلت: {reason_text}\n\n{form_text}',
    'chat_body': f'ℹ️ قرارداد باز شما به دلیل «{reason_text}» لغو شد.\n\n{form_text}',
    'other_team_id': other_team_id,
   }
  return notices

 async def process_outbox_ids(ids):
  for outbox_id in ids or []:
   await _process_outbox_id(outbox_id)

 @dp.message(StateFilter(None), F.text.in_({'تیم‌ها', '📋 تیم‌ها', '🏟 تیم‌ها'}))
 async def admin_teams_button(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT * FROM teams WHERE active=1 ORDER BY name')
  lines=[f"{team_display(x['name'])} — <code>{', '.join(map(str, manager_ids(x['id'])))}</code>" for x in rows]
  for chunk in chunk_message_lines('🏟️ تیم‌های ثبت‌شده', lines or ['📋 هیچ تیم فعالی ثبت نشده است.']):
   await safe_answer(m, pe(chunk))

 @dp.message(StateFilter(None), F.text.in_({'قراردادها', '📑 قراردادها', '📔 قراردادها'}))
 async def admin_deals_button(m: Message):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT * FROM deals ORDER BY id DESC LIMIT 20')
  lines=[f"#{x['id']} {html_escape(str(x['player'] or ''))} — {html_escape(str(x['status'] or ''))}" for x in rows]
  for chunk in chunk_message_lines('📔 قراردادهای اخیر', lines or ['📑 قراردادی ثبت نشده است.']):
   await safe_answer(m, pe(chunk))

 @dp.message(StateFilter(None), F.text.in_({'حذف تیم', '🗑️ حذف تیم'}))
 async def admin_remove_team_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT * FROM teams WHERE active=1 ORDER BY name')
  if not rows:
   return await safe_answer(m, pe('📋 هیچ تیم فعالی برای غیرفعال‌سازی وجود ندارد.'))
  await s.clear()
  await s.set_state(S.remteamid)
  await safe_answer(m, pe('🗑️ تیمی را که می‌خواهید غیرفعال کنید از دکمه‌های زیر انتخاب کنید. قراردادهای باز آن تیم لغو و به کانال اعلام می‌شوند.'), reply_markup=with_cancel(team_keyboard_markup(rows)))

 @dp.message(StateFilter(None), F.text.in_({'حذف مدیر تیم', '➖ حذف مدیر تیم'}))
 async def admin_remove_manager_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات مجاز است.'))
  managers=q('SELECT tm.tg,t.name FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE t.active=1 ORDER BY t.name,tm.tg')
  if not managers:
   return await safe_answer(m, pe('📋 مدیر فعالی برای حذف وجود ندارد.'))
  await s.clear()
  await s.set_state(S.remmanagerid)
  manager_lines=[f"{r['tg']} — {html_escape(r['name'])}" for r in managers]
  chunks=chunk_message_lines('➖ آیدی عددی مدیر موردنظر را از فهرست زیر ارسال کنید:', manager_lines)
  for index, chunk in enumerate(chunks):
   await safe_answer(m, pe(chunk + ('\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.' if index == len(chunks)-1 else '')),
                     reply_markup=cancel_kb() if index == len(chunks)-1 else None)

 @dp.message(StateFilter(None), F.text.in_({'حذف مالک', '➖ حذف مالک'}))
 async def admin_remove_owner_button(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.'))
  rows=q('SELECT tg FROM owners WHERE tg<>?',(OWNER,))
  if not rows:
   return await safe_answer(m, pe('📋 مالک دیگری برای حذف ثبت نشده است.'))
  await s.clear()
  await s.set_state(S.ownerremove)
  await safe_answer(m, pe('👑 آیدی عددی مالکی را که می‌خواهید حذف کنید ارسال کنید:\n'+'\n'.join(str(r['tg']) for r in rows)+'\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(S.source, F.text == '🔎 جست‌وجو')
 @dp.message(S.dest, F.text == '🔎 جست‌وجو')
 @dp.message(S.remteamid, F.text == '🔎 جست‌وجو')
 @dp.message(S.premium_team, F.text == '🔎 جست‌وجو')
 async def begin_team_search(m: Message, state: FSMContext):
  await state.update_data(team_search_return=(await state.get_state()))
  await state.set_state(S.team_search)
  await safe_answer(m, pe('🔎 نام تیم موردنظر را وارد کنید:'), reply_markup=cancel_kb())

 @dp.message(S.team_search)
 async def search_team(m: Message, state: FSMContext):
  query_text = clean_input(m.text or '')
  if not query_text:
   return await safe_answer(m, pe('⚠️ نام تیم را وارد کنید.'))
  teams = q('SELECT * FROM teams WHERE active=1 ORDER BY name')
  key = _team_match_key(query_text)
  exact = [row for row in teams if _team_match_key(row['name']) == key]
  matches = exact or [row for row in teams if key in _team_match_key(row['name'])]
  if not matches:
   return await safe_answer(m, pe('❌ تیمی یافت نشد. دوباره نام تیم را وارد کنید.'), reply_markup=cancel_kb())
  selected = matches[0]
  data = await state.get_data()
  return_state = data.get('team_search_return')
  if return_state:
   await state.set_state(return_state)
  else:
   await state.clear()
  selected_icon_id, _selected_fallback = _team_logo_data(selected['name'])
  selected_button = KeyboardButton(text=team_keyboard_display(selected['name']),
      icon_custom_emoji_id=(selected_icon_id if selected_icon_id and selected_icon_id not in INVALID_CUSTOM_EMOJI_IDS and BUTTON_CUSTOM_EMOJI_STATE is not False else None),
      style='primary')
  one_team_markup = ReplyKeyboardMarkup(
   keyboard=[[selected_button], [KeyboardButton(text='❌ لغو عملیات', style='danger')]],
   resize_keyboard=True, input_field_placeholder='تیم پیدا شده را انتخاب کنید…'
  )
  await safe_answer(m, pe(f'✅ تیم پیدا شد: {team_display(selected["name"])}'), reply_markup=one_team_markup)

 @dp.message(StateFilter(None), F.text == '✨ ایموجی پرمیوم')
 async def premium_team_start(m: Message, state: FSMContext):
  if not owner(m.from_user.id):
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالک ربات مجاز است.'))
  await state.clear()
  await state.set_state(S.premium_team)
  teams = q('SELECT * FROM teams WHERE active=1 ORDER BY name')
  await safe_answer(m, pe('✨ نام تیمی را که می‌خواهید ایموجی پرمیوم به آن اختصاص دهید، وارد کنید:'),
                    reply_markup=with_cancel(team_keyboard_markup(teams)))

 @dp.message(S.premium_team)
 async def premium_team_choose(m: Message, state: FSMContext):
  if not owner(m.from_user.id):
   await state.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالک ربات مجاز است.'))
  selected = find_active_team_by_display(m.text or '')
  if not selected:
   return await safe_answer(m, pe('⚠️ لطفاً نام یکی از تیم‌های موجود را انتخاب کنید.'))
  await state.update_data(premium_team_name=selected['name'])
  await state.set_state(S.premium_id)
  await safe_answer(m, pe(f'🆔 شناسه ایموجی پرمیوم برای تیم {html_escape(selected["name"])} را ارسال کنید:'), reply_markup=cancel_kb())

 @dp.message(S.premium_id)
 async def premium_team_set_id(m: Message, state: FSMContext):
  if not owner(m.from_user.id):
   await state.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالک ربات مجاز است.'))
  emoji_id = ascii_digits((m.text or '').strip())
  if not emoji_id.isdigit():
   return await safe_answer(m, pe('⚠️ شناسه ایموجی باید فقط شامل عدد باشد.'))
  data = await state.get_data()
  team_name = data.get('premium_team_name')
  if not team_name or not q('SELECT 1 FROM teams WHERE name=? AND active=1', (team_name,), True):
   await state.clear()
   return await safe_answer(m, pe('⚠️ تیم انتخاب‌شده دیگر فعال نیست؛ دوباره از پنل مدیریت شروع کنید.'), reply_markup=admin_kb())
  try:
   valid, invalid = await _verify_custom_emoji_batch([emoji_id])
   if invalid or not valid:
    return await safe_answer(m, pe('❌ این شناسه در تلگرام معتبر شناخته نشد. شناسه صحیح را ارسال کنید.'))
   _persist_team_emoji(team_name, emoji_id=emoji_id)
   INVALID_CUSTOM_EMOJI_IDS.discard(emoji_id)
  except Exception:
   logging.exception('Could not save Premium emoji for team %s', team_name)
   return await safe_answer(m, pe('⚠️ ذخیره ایموجی انجام نشد؛ دوباره تلاش کنید.'))
  await state.clear()
  await safe_answer(m, pe(f'✅ ایموجی پرمیوم برای تیم {html_escape(team_name)} ثبت شد.'), reply_markup=admin_kb())

 @dp.message(S.bulkteams)
 async def bulkteams(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ دسترسی این عملیات فقط برای مالک ربات است.'))
  lines=(m.text or '').splitlines(); added=[]; pending=[]; rejected=[]; bad=[]
  for line in lines:
   line=line.strip()
   if not line: continue
   separator = ':' if ':' in line else ('|' if '|' in line else ('\t' if '\t' in line else None))
   if not separator:
    bad.append(line); continue
   name, external_id=line.split(separator,1)
   name=name.strip(); external_id=external_id.strip()
   leading_emoji, clean_name = _extract_leading_emoji(name)
   name = clean_name
   if not name or len(name)>80 or not external_id:
    bad.append(line); continue
   try:
    numeric = ascii_digits(external_id)
    if numeric.isdigit():
     manager_id = parse_bounded_int(numeric, minimum=1, maximum=9_999_999_999_999_999)
     store.add_team_with_manager(name, manager_id)
     if leading_emoji:
      _persist_team_emoji(name, fallback_emoji=leading_emoji)
     added.append(f'{html_escape((leading_emoji + " ") if leading_emoji else "")}{html_escape(name)} — آیدی {manager_id}')
    else:
     username=norm_username(external_id)
     if not valid_username(username):
      bad.append(line); continue
     q('INSERT INTO pending_teams(name,username) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET username=excluded.username',(name,username))
     if leading_emoji:
      _persist_team_emoji(name, fallback_emoji=leading_emoji)
     pending.append(f'{html_escape((leading_emoji + " ") if leading_emoji else "")}{html_escape(name)} — @{html_escape(username)}')
   except (sqlite3.IntegrityError, ValueError) as exc:
    logging.warning('Bulk team row rejected: %s (%s)', name, exc)
    rejected.append(f'{html_escape(name)} — {html_escape(external_id)}')
  await s.clear()
  parts=[]
  if added: parts.append('✅ تیم‌های جدید با موفقیت ثبت یا فعال شدند و مدیرشان دسترسی گرفت:\n'+'\n'.join(added))
  if pending: parts.append('⏳ تیم‌های در انتظار شروع مدیر:\n'+'\n'.join(pending)+'\nمدیر باید با همان حساب کاربری یک‌بار /start را بزند.')
  if rejected: parts.append('⚠️ این موارد ثبت نشدند؛ نام تیم تکراری است یا آیدی مدیر قبلاً به تیم دیگری وصل شده است:\n'+'\n'.join(rejected))
  if bad: parts.append('❗ خطوط نامعتبر:\n'+'\n'.join(html_escape(x) for x in bad))
  if not parts: parts=['⚠️ هیچ تیمی ثبت نشد. قالب را به‌شکل «نام تیم: آیدی عددی یا @username» ارسال کنید.']
  response_chunks=chunk_message_lines('🏟️ نتیجه ثبت تیم‌ها', parts, limit=3500)
  for index, chunk in enumerate(response_chunks):
   await safe_answer(m, chunk, reply_markup=admin_kb() if index == len(response_chunks)-1 else None)

 @dp.message(S.remteamid)
 async def remove_team_by_id(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالک ربات مجاز است.'))
  selected=find_active_team_by_display(m.text or '')
  if not selected:
   return await safe_answer(m, pe('⚠️ لطفاً نام یکی از تیم‌های نمایش‌داده‌شده را انتخاب کنید.'), reply_markup=with_cancel(team_keyboard_markup(q('SELECT * FROM teams WHERE active=1 ORDER BY name'))))
  team_id=selected['id']
  affected_listings=q("SELECT * FROM player_listings WHERE seller_team=? AND status IN ('active','pending')", (team_id,))
  deal_notices=build_team_deal_cancellation_notices(team_id, 'غیرفعال شدن تیم')
  try:
   result=store.deactivate_team(team_id, deal_notices=deal_notices, channel_target=str(CHANNEL) if CHANNEL else None)
  except ValueError as exc:
   return await safe_answer(m, pe(f'⚠️ {html_escape(str(exc))}'), reply_markup=admin_kb())
  except Exception:
   logging.exception('Could not deactivate team %s', team_id)
   return await safe_answer(m, pe('⚠️ غیرفعال‌سازی تیم انجام نشد؛ دوباره تلاش کنید.'), reply_markup=admin_kb())
  for listing in affected_listings:
   await edit_listing_channel(listing, 'تیم فروشنده غیرفعال شد؛ آگهی لغو شد')
  await process_outbox_ids(result.get('outbox_ids', []))
  await s.clear()
  await safe_answer(m, pe(f'✅ تیم {team_display(selected["name"])} غیرفعال شد؛ آگهی‌ها تعیین تکلیف و قراردادهای باز لغو و به طرف مقابل/کانال اطلاع داده شدند.'), reply_markup=admin_kb())

 @dp.message(S.remmanagerid)
 async def remove_manager_by_id(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالک ربات مجاز است.'))
  try: manager_id=parse_bounded_int(m.text, minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ لطفاً آیدی عددی معتبر ارسال کنید.'))
  linked=q('SELECT team_id FROM team_managers WHERE tg=?',(manager_id,),True)
  if not linked:
   await s.clear()
   return await safe_answer(m, pe('⚠️ مدیری با این آیدی پیدا نشد.'), reply_markup=admin_kb())
  team_id=linked['team_id']
  last_manager=q('SELECT COUNT(*) n FROM team_managers WHERE team_id=?',(team_id,),True)['n']==1
  affected_listings=q("SELECT * FROM player_listings WHERE seller_team=? AND status IN ('active','pending')", (team_id,)) if last_manager else []
  deal_notices=build_team_deal_cancellation_notices(team_id, 'حذف آخرین مدیر تیم') if last_manager else {}
  try:
   result=store.remove_manager(
    manager_id, deal_notices=deal_notices, channel_target=str(CHANNEL) if CHANNEL else None,
   )
   if result is None:
    await s.clear()
    return await safe_answer(m, pe('⚠️ مدیر موردنظر دیگر در سامانه ثبت نیست.'), reply_markup=admin_kb())
  except Exception:
   logging.exception('Failed to remove team manager %s', manager_id)
   return await safe_answer(m, pe('⚠️ حذف مدیر انجام نشد؛ دوباره تلاش کنید.'), reply_markup=admin_kb())
  if last_manager:
   for listing in affected_listings:
    await edit_listing_channel(listing, 'آخرین مدیر تیم حذف شد؛ آگهی لغو شد')
  await process_outbox_ids(result.get('outbox_ids', []))
  await s.clear()
  await safe_answer(m, pe('✅ دسترسی مدیر حذف شد. اگر آخرین مدیر بوده باشد، تیم نیز غیرفعال و قراردادهای باز لغو شده‌اند.'), reply_markup=admin_kb())

 @dp.message(S.ownerremove)
 async def remove_owner_by_id(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id):
   await s.clear()
   return await safe_answer(m, pe('⛔️ این عملیات فقط برای مالکین ربات مجاز است.'))
  try: target=parse_bounded_int(m.text, minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ لطفاً آیدی عددی معتبر ارسال کنید.'))
  if target==OWNER:
   return await safe_answer(m, pe('🔒 امکان حذف مالک اصلی ربات وجود ندارد.'))
  changed=q('DELETE FROM owners WHERE tg=?',(target,))
  await s.clear()
  await safe_answer(m, pe('✅ دسترسی مالک با موفقیت لغو شد.' if changed else '⚠️ این آیدی در فهرست مالکان وجود ندارد.'),reply_markup=admin_kb())

 @dp.callback_query(F.data=='adm:addowner')
 async def adm_addowner(c: CallbackQuery, state: FSMContext):
  s=state
  if not owner(c.from_user.id): return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  await s.clear()
  await s.set_state(S.ownerid); await safe_answer(c.message, pe('🤝 لطفاً شناسهٔ عددی مالک جدید را ارسال فرمایید:')); await c.answer()

 @dp.message(S.ownerid)
 async def ownerid(m: Message, state: FSMContext):
  s=state
  if not owner(m.from_user.id): return
  v=(m.text or '').strip()
  try: target=parse_bounded_int(v, minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ شناسهٔ واردشده معتبر نیست؛ لطفاً یک عدد مثبت ارسال فرمایید.'))
  if owner(target):
   await s.clear()
   return await safe_answer(m, pe('ℹ️ این حساب از قبل مالک ربات است.'))
  q('INSERT INTO owners(tg) VALUES(?)',(target,)); await s.clear(); await safe_answer(m, pe('✅ مالک جدید با موفقیت ثبت شد.'))
  await send_queued(target, pe('👑 دسترسی مالکیت ربات برای شما فعال شد.'))

 @dp.callback_query(F.data=='adm:removeowner')
 async def adm_removeowner(c: CallbackQuery):
  if not owner(c.from_user.id): return await c.answer('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.',show_alert=True)
  rows=q('SELECT tg FROM owners WHERE tg<>?',(OWNER,))
  if not rows: return await c.answer('📋 مالک دیگری برای حذف در سامانه ثبت نشده است.',show_alert=True)
  await safe_answer(c.message, pe('👑 مالک موردنظر را برای حذف انتخاب فرمایید:'),reply_markup=kb([[(str(r['tg']),'adm:owner-del:'+str(r['tg']))] for r in rows]))
  await c.answer()

 @dp.callback_query(F.data.startswith('adm:owner-del:'))
 async def adm_owner_del(c: CallbackQuery):
  if not owner(c.from_user.id): return await c.answer('⛔️ دسترسی به این بخش صرفاً برای مالکین ربات امکان‌پذیر است.',show_alert=True)
  try: target=parse_bounded_int(c.data.rsplit(':',1)[1], minimum=1, maximum=9_999_999_999_999_999)
  except ValueError: return await c.answer('شناسه مالک نامعتبر است.', show_alert=True)
  if target==OWNER: return await c.answer('🔒 امکان حذف مالک اصلی ربات وجود ندارد.',show_alert=True)
  q('DELETE FROM owners WHERE tg=?',(target,))
  await safe_answer(c.message, pe('✅ دسترسی مالک انتخاب‌شده با موفقیت لغو شد.'))
  await c.answer()

 @dp.callback_query(F.data=='adm:teams')
 async def adm_teams(c: CallbackQuery):
  if not owner(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  rows=q('SELECT * FROM teams WHERE active=1 ORDER BY name')
  lines=[f"{team_display(x['name'])} — <code>{', '.join(map(str, manager_ids(x['id'])))}</code>" for x in rows]
  for chunk in chunk_message_lines('🏟️ تیم‌های ثبت‌شده', lines or ['📋 در حال حاضر هیچ تیمی در سامانه ثبت نشده است.']):
   await safe_answer(c.message, pe(chunk))
  await c.answer()

 @dp.callback_query(F.data=='adm:remteam')
 async def adm_remteam(c: CallbackQuery):
  if not owner(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  rows=q('SELECT * FROM teams WHERE active=1')
  if not rows:return await c.answer('📋 در حال حاضر هیچ تیمی در سامانه ثبت نشده است.',show_alert=True)
  await safe_answer(c.message, pe('🗑️ لطفاً تیم موردنظر برای غیرفعال‌سازی را انتخاب فرمایید:'),reply_markup=kb([[(team_display(x['name']),'adm:delteam:'+str(x['id']))] for x in rows])); await c.answer()

 @dp.callback_query(F.data.startswith('adm:delteam:'))
 async def adm_delteam(c: CallbackQuery):
  if not owner(c.from_user.id):
   return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.', show_alert=True)
  try: team_id = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except ValueError: return await c.answer('شناسه تیم نامعتبر است.', show_alert=True)
  team_row = q('SELECT id,name FROM teams WHERE id=? AND active=1', (team_id,), True)
  if not team_row:
   return await c.answer('این تیم وجود ندارد یا قبلاً غیرفعال شده است.', show_alert=True)
  affected_listings = q("SELECT * FROM player_listings WHERE seller_team=? AND status IN ('active','pending')", (team_id,))
  deal_notices = build_team_deal_cancellation_notices(team_id, 'غیرفعال شدن تیم')
  try:
   deactivation = store.deactivate_team(team_id, deal_notices=deal_notices, channel_target=str(CHANNEL) if CHANNEL else None)
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Could not deactivate team %s', team_id)
   return await c.answer('غیرفعال‌سازی تیم انجام نشد.', show_alert=True)
  for listing in affected_listings:
   await edit_listing_channel(listing, 'تیم فروشنده غیرفعال شد؛ آگهی لغو شد')
  await process_outbox_ids(deactivation.get('outbox_ids', []))
  await safe_answer(c.message, pe(f'✅ {team_display(team_row["name"])} غیرفعال شد؛ آگهی‌ها و قراردادهای باز تعیین تکلیف شدند.'))
  await c.answer()

 @dp.callback_query(F.data=='adm:deals')
 async def adm_deals(c: CallbackQuery):
  if not owner(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  rows=q('SELECT * FROM deals ORDER BY id DESC LIMIT 20')
  lines=[f"#{x['id']} {html_escape(str(x['player'] or ''))} — {html_escape(str(x['status'] or ''))}" for x in rows]
  for chunk in chunk_message_lines('📔 قراردادهای اخیر', lines or ['📑 در حال حاضر قراردادی ثبت نشده است.']):
   await safe_answer(c.message, pe(chunk))
  await c.answer()

 @dp.message(S.player)
 async def player(m: Message, state: FSMContext):
  s=state
  value=(m.text or '').strip()
  if not value or len(value)>100:return await safe_answer(m, pe('⚠️ نام بازیکن باید بین ۱ تا ۱۰۰ نویسه باشد.'))
  await s.update_data(player=value); await s.set_state(S.pos)
  
  await safe_answer(
   m,
   pe('🎯 پست بازیکن را از دکمه‌های رنگی پایین صفحه انتخاب کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید:'),
   reply_markup=player_position_keyboard(),
  )

 @dp.message(S.pos)
 async def pos(m: Message, state: FSMContext):
  s=state
  position = parse_player_position(m.text)
  if not position:
      return await safe_answer(
       m, pe('⚠️ لطفاً یکی از پست‌های رنگی نمایش‌داده‌شده در پایین صفحه را انتخاب کنید.'),
       reply_markup=player_position_keyboard(),
      )
  await s.update_data(pos=position); z=await s.get_data(); ts=q('SELECT * FROM teams WHERE active=1 AND id<>?',(z['old'],))
  if not ts:
   await s.clear(); return await safe_answer(m, pe('⚠️ تیم مقصد فعالی وجود ندارد؛ عملیات لغو شد.'),reply_markup=main_kb())
  await s.set_state(S.dest); await safe_answer(m, pe('🏟️ تیم مقصد را از فهرست زیر انتخاب کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید:'),reply_markup=with_cancel(team_keyboard_markup(ts)))

 @dp.message(S.dest)
 async def dest(m: Message, state: FSMContext):
  s = state
  data = await s.get_data()
  old_id = data.get('old')
  current_team = team(m.from_user.id)
  if not owner(m.from_user.id) and (not current_team or current_team['id'] != old_id):
   return await safe_answer(m, pe('⛔️ دسترسی مجاز نیست یا تیم مبدأ با تیم شما تطابق ندارد.'))
  destination = find_active_team_by_display(m.text or '')
  if not destination:
   return await safe_answer(m, pe('⚠️ لطفاً یکی از تیم‌های نمایش‌داده‌شده در صفحه‌کلید را دقیقاً انتخاب فرمایید.'))
  if destination['id'] == old_id:
   return await safe_answer(m, pe('⚠️ تیم مقصد نمی‌تواند همان تیم مبدأ باشد.'))
  await s.update_data(new=int(destination['id']))
  await s.set_state(S.amount)
  await safe_answer(m, pe(f'🏟️ تیم مقصد انتخاب‌شده: {team_display(destination["name"])}\n💵 مبلغ قرارداد را به‌صورت عدد وارد کنید.\n\nبرای مثال: 10000\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(S.amount)
 async def amount(m: Message, state: FSMContext):
  s=state
  try: amount_value=parse_bounded_int(m.text, minimum=0, maximum=999_999_999_999)
  except ValueError: return await safe_answer(m, pe('⚠️ مبلغ قرارداد باید عددی، غیرمنفی و حداکثر ۱۲ رقمی باشد.\n\nبرای مثال: 10000\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())
  await s.update_data(amount=amount_value); await s.set_state(S.duration); await safe_answer(m, pe('🗓️ مدت قرارداد را وارد کنید.\n\nبرای مثال: 2 فصل\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(S.duration)
 async def duration(m: Message, state: FSMContext):
  s=state
  z=await s.get_data()
  old=q('SELECT * FROM teams WHERE id=? AND active=1',(z.get('old'),),True)
  new=q('SELECT * FROM teams WHERE id=? AND active=1',(z.get('new'),),True)
  duration_value=(m.text or '').strip()
  still_authorized = owner(m.from_user.id) or bool(q('SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1', (z.get('old'), m.from_user.id), True))
  if not still_authorized:
   await s.clear()
   return await safe_answer(m, pe('⛔️ دسترسی شما هنگام ثبت قرارداد تغییر کرده است؛ عملیات لغو شد.'), reply_markup=main_kb())
  if not old or not new or old['id'] == new['id'] or not duration_value or len(duration_value)>80:
   await s.clear(); return await safe_answer(m, pe('⚠️ اطلاعات تیم یا مدت قرارداد معتبر نیست؛ لطفاً فرایند ثبت قرارداد را دوباره آغاز کنید.'),reply_markup=main_kb())
  if 'فصل' not in duration_value:
   duration_value += ' فصل'
  player_name = str(z.get('player') or '').strip()
  try:
   created = store.create_deal(
    player=player_name,
    position=z.get('pos'),
    old_team=int(z['old']),
    new_team=int(z['new']),
    amount=int(z['amount']),
    duration=duration_value,
    proposer_id=m.from_user.id,
    notification_factory=deal_notification_payload,
   )
   i = created['deal_id']
  except ValueError as exc:
   await s.clear()
   return await safe_answer(m, pe(f'⚠️ {html_escape(str(exc))}'), reply_markup=main_kb(owner(m.from_user.id)))
  except Exception:
   logging.exception('Could not create transfer deal')
   await s.clear()
   return await safe_answer(m, pe('⚠️ ثبت قرارداد انجام نشد؛ لطفاً دوباره تلاش کنید.'), reply_markup=main_kb(owner(m.from_user.id)))
  await s.clear()
  await safe_answer(m, pe('✅ پیشنهاد قرارداد ثبت شد و اعلان آن برای تیم مقصد در صف ارسال قرار گرفت.'),reply_markup=main_kb(owner(m.from_user.id)))
  await process_outbox_ids(created.get('notification_ids', []))

 @dp.callback_query(F.data.startswith('deal:accept:'))
 async def deal_accept(c: CallbackQuery):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or not is_turn(c.from_user.id, x):
   return await c.answer('این قرارداد برای بررسی به حساب شما ارجاع نشده است.', show_alert=True)
  if x['status'] not in ('pending', 'counter'):
   return await c.answer('وضعیت این قرارداد امکان تأیید ندارد.', show_alert=True)
  if x['swap_player']:
   announcement = form(x, is_channel=True, finalized=True)
  else:
   announcement = '🎉 <b>قرارداد نهایی شد!</b>\n\n' + form(x, is_channel=True)
  try:
   # The current party's acceptance is the final approval; there is no second
   # "finalize" button or confirmation hop.
   completed = store.finalize_deal(
    i, x['turn_team'], c.from_user.id,
    channel_target=str(CHANNEL) if CHANNEL else None,
    channel_announcement=announcement if CHANNEL else None,
    notification_body=announcement,
   )
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to finalize accepted contract %s', i)
   return await c.answer('نهایی‌سازی قرارداد انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  if completed.get('channel_outbox_id'):
   await _process_outbox_id(completed['channel_outbox_id'])
  for outbox_id in completed.get('chat_outbox_ids', []):
   await _process_outbox_id(outbox_id)
  await safe_answer(c.message, pe('✅ قرارداد با تأیید شما مستقیماً نهایی شد و مالکیت بازیکنان به‌روزرسانی شد.'))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear accepted contract keyboard', exc_info=True)
  await c.answer('✅ قرارداد نهایی شد.')

 @dp.callback_query(F.data.startswith('deal:cancel:'))
 async def deal_cancel(c: CallbackQuery):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] in ('completed', 'cancelled'):
   return await c.answer('این قرارداد دیگر فعال نیست.', show_alert=True)
  is_party = bool(q('SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.tg=? AND tm.team_id IN (?,?) AND t.active=1', (c.from_user.id, x['old'], x['new']), True))
  if not is_party and not owner(c.from_user.id):
   return await c.answer('فقط مدیران دو تیم یا مالک ربات می‌توانند قرارداد را لغو کنند.', show_alert=True)
  cancellation_notice = '❌ <b>قرارداد لغو شد</b>\n\n' + form(x, is_channel=True)
  try:
   cancelled = store.cancel_deal(
    i, c.from_user.id,
    channel_target=str(CHANNEL) if CHANNEL else None,
    channel_announcement=cancellation_notice if CHANNEL else None,
    notification_body=cancellation_notice,
   )
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to cancel contract %s', i)
   return await c.answer('لغو قرارداد انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  if cancelled.get('channel_outbox_id'):
   await _process_outbox_id(cancelled['channel_outbox_id'])
  for outbox_id in cancelled.get('chat_outbox_ids', []):
   await _process_outbox_id(outbox_id)
  await safe_answer(c.message, pe('✅ قرارداد لغو شد.'))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear cancelled contract keyboard', exc_info=True)
  await c.answer('قرارداد لغو شد.')

 @dp.callback_query(F.data.startswith('deal:edit:'))
 async def deal_edit_start(c: CallbackQuery, state: FSMContext):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] not in ('pending', 'counter') or not is_turn(c.from_user.id, x):
   return await c.answer('شما اجازه ویرایش این قرارداد را ندارید.', show_alert=True)
  await state.clear()
  await state.update_data(i=i)
  await state.set_state(S.edit)
  await safe_answer(c.message, pe('💵 مبلغ جدید را به عدد وارد کنید.\n\nبرای مثال: 10000\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())
  await c.answer()

 @dp.message(S.edit)
 async def editval(m: Message, state: FSMContext):
  data = await state.get_data()
  i = data.get('i')
  try: value_num=parse_bounded_int(m.text, minimum=0, maximum=999_999_999_999)
  except ValueError: value_num=None
  x = deal(i) if i else None
  if value_num is None or not x:
   return await safe_answer(m, pe('⚠️ مبلغ نامعتبر است یا دسترسی لازم را ندارید.'))
  try:
   updated = store.edit_deal_amount(i, m.from_user.id, value_num, notification_factory=deal_notification_payload)
  except ValueError as exc:
   return await safe_answer(m, pe(f'⚠️ {html_escape(str(exc))}'))
  except Exception:
   logging.exception('Could not update amount for deal %s', i)
   return await safe_answer(m, pe('⚠️ ویرایش مبلغ انجام نشد؛ دوباره تلاش کنید.'))
  await state.clear()
  await safe_answer(m, pe('💵 مبلغ اصلاح شد و اعلان پیشنهاد جدید در صف ارسال قرار گرفت.'), reply_markup=main_kb(owner(m.from_user.id)))
  await process_outbox_ids(updated.get('notification_ids', []))

 @dp.callback_query(F.data.startswith('deal:swap:'))
 async def deal_swap_start(c: CallbackQuery, state: FSMContext):
  try:
   i = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except (ValueError, IndexError):
   return await c.answer('شناسه قرارداد نامعتبر است.', show_alert=True)
  x = deal(i)
  if not x or x['status'] not in ('pending', 'counter') or not is_turn(c.from_user.id, x):
   return await c.answer('شما اجازه پیشنهاد طاق در این قرارداد را ندارید.', show_alert=True)
  await state.clear()
  await state.update_data(i=i)
  await state.set_state(S.swapname)
  await safe_answer(c.message, pe('🤝 نام بازیکن پیشنهادی را وارد کنید.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())
  await c.answer()

 @dp.message(S.swapname)
 async def swapname(m: Message, state: FSMContext):
  offered = (m.text or '').strip()
  if not offered or len(offered) > 100 or '\n' in offered:
   return await safe_answer(m, pe('⚠️ نام بازیکن باید بین ۱ تا ۱۰۰ نویسه و در یک خط باشد.'))
  await state.update_data(swap=offered)
  await state.set_state(S.swapcash)
  await safe_answer(m, pe('💵 مبلغ اضافه همراه بازیکن طاق را به عدد وارد کنید.\n\nبرای مثال: 5000\nاگر مبلغ اضافه‌ای پرداخت نمی‌شود، عدد ۰ را بفرستید؛ در این حالت مبلغ قبلی قرارداد هم صفر می‌شود.\n\nبرای لغو عملیات، دکمه «❌ لغو عملیات» را بزنید.'), reply_markup=cancel_kb())

 @dp.message(S.swapcash)
 async def swapcash(m: Message, state: FSMContext):
  data = await state.get_data()
  i = data.get('i')
  try: value_num=parse_bounded_int(m.text, minimum=0, maximum=999_999_999_999)
  except ValueError: value_num=None
  x = deal(i) if i else None
  if value_num is None or not x or x['status'] not in ('pending', 'counter') or not is_turn(m.from_user.id, x):
   return await safe_answer(m, pe('⚠️ مبلغ اضافه نامعتبر است یا دسترسی لازم را ندارید.'))
  offered = (data.get('swap') or '').strip()
  if not offered or len(offered) > 100:
   await state.clear()
   return await safe_answer(m, pe('⚠️ نام بازیکن پیشنهادی معتبر نیست؛ لطفاً پیشنهاد طاق را دوباره ثبت کنید.'))
  try:
   updated = store.set_swap_offer(i, m.from_user.id, offered, value_num, notification_factory=deal_notification_payload)
  except ValueError as exc:
   return await safe_answer(m, pe(f'⛔️ {html_escape(str(exc))}'))
  except Exception:
   logging.exception('Could not atomically reserve proposed swap player for deal %s', i)
   await state.clear()
   return await safe_answer(m, pe('⚠️ ثبت پیشنهاد طاق انجام نشد؛ لطفاً دوباره تلاش کنید.'), reply_markup=main_kb(owner(m.from_user.id)))
  await state.clear()
  await safe_answer(m, pe('🤝 پیشنهاد بازیکن طاق ثبت شد و اعلان آن در صف ارسال قرار گرفت.'), reply_markup=main_kb(owner(m.from_user.id)))
  await process_outbox_ids(updated.get('notification_ids', []))

 @dp.callback_query(F.data.startswith('market:buy:'))
 async def market_buy(c: CallbackQuery):
  buyer = team(c.from_user.id)
  if not buyer:
   return await c.answer('فقط مدیران تیم‌های ثبت‌شده می‌توانند درخواست خرید ارسال کنند.', show_alert=True)
  try: listing_id = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  listing = q("SELECT l.*, t.name seller_name FROM player_listings l JOIN teams t ON t.id=l.seller_team WHERE l.id=? AND t.active=1", (listing_id,), True)
  if not listing or listing['status'] != 'active':
   return await c.answer('این آگهی دیگر برای خرید در دسترس نیست.', show_alert=True)
  token = secrets.token_hex(16)
  notification_body, markup_json = build_purchase_notification_payload({
   'id': listing_id, 'player': listing['player'], 'buyer_team': buyer['id'],
   'price': listing['price'], 'request_token': token,
  })
  try:
   purchase = store.create_purchase_request(
    listing_id, buyer['id'], c.from_user.id,
    token=token,
    notification_body=notification_body,
    markup_json=markup_json,
   )
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to register player purchase request')
   return await c.answer('ثبت درخواست خرید انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  for outbox_id in purchase.get('notification_ids', []):
   await _process_outbox_id(outbox_id)
  withdraw = InlineKeyboardMarkup(inline_keyboard=[[
   inline_button('🤝 لغو درخواست خرید', callback_data=f'market:withdraw:{listing_id}:{token}', style='danger')
  ]])
  await safe_answer(c.message, pe(f'✅ درخواست خرید بازیکن «{html_escape(listing["player"])}» از تیم {seller_team_name} ثبت شد و اعلان آن در صف ارسال به فروشنده قرار گرفت.\nپس از تأیید تیم فروشنده، انتقال نهایی می‌شود.\n⚠️ پرداخت واقعی از طریق ربات انجام نمی‌شود و باید جداگانه هماهنگ شود.'), reply_markup=withdraw)
  await c.answer('درخواست خرید برای تیم فروشنده ثبت شد.')

 @dp.callback_query(F.data.startswith('market:approve:'))
 async def market_approve(c: CallbackQuery):
  seller = team(c.from_user.id)
  parts = c.data.split(':')
  if len(parts) != 4:
   return await c.answer('شناسه درخواست خرید نامعتبر است.', show_alert=True)
  try: listing_id = parse_bounded_int(parts[2], minimum=1, maximum=999_999_999_999)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  token = parts[3]
  if not seller:
   return await c.answer('فقط مدیر تیم فروشنده می‌تواند درخواست را تأیید کند.', show_alert=True)
  listing = q('SELECT * FROM player_listings WHERE id=?', (listing_id,), True)
  if not listing or listing['seller_team'] != seller['id']:
   return await c.answer('این درخواست متعلق به تیم شما نیست.', show_alert=True)
  buyer_team_id = listing['buyer_team']
  buyer_row = q('SELECT id,name FROM teams WHERE id=? AND active=1', (buyer_team_id,), True)
  buyer_name = buyer_row['name'] if buyer_row else 'تیم خریدار'
  sale_notice = '🎉 <b>انتقال بازیکن نهایی شد!</b>\n\n' + sale_contract_form(
   listing['player'], seller['name'], buyer_name, listing['price'], listing['position']
  )
  try:
   completed = store.approve_purchase(
    listing_id, token, seller['id'], c.from_user.id,
    channel_target=str(CHANNEL) if CHANNEL else None,
    channel_announcement=sale_notice if CHANNEL else None,
    notification_body=sale_notice,
   )
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  except Exception:
   logging.exception('Failed to approve player purchase')
   return await c.answer('نهایی‌سازی انتقال انجام نشد؛ دوباره تلاش کنید.', show_alert=True)
  buyer_team_id = completed['buyer_team']
  # Mark the original advertisement as sold. The finalized-sale contract
  # form is already in the durable channel outbox, atomically with the transfer.
  await edit_listing_channel(listing, 'فروخته شد')
  channel_outbox_id = completed.get('channel_outbox_id')
  if channel_outbox_id:
   channel_sent = await _process_outbox_id(channel_outbox_id)
   if not channel_sent:
    logging.warning('Marketplace sale %s finalized; contract form remains queued for channel retry', listing_id)
  for outbox_id in completed.get('chat_outbox_ids', []):
   await _process_outbox_id(outbox_id)
  if not CHANNEL:
   logging.error('Marketplace sale %s finalized, but CHANNEL_ID is empty; channel post could not be queued', listing_id)
  await safe_answer(c.message, pe('✅ انتقال بازیکن نهایی شد و فرم قرارداد برای ارسال به کانال ثبت شد.'))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear purchase keyboard', exc_info=True)
  await c.answer('✅ انتقال بازیکن نهایی شد.')

 @dp.callback_query(F.data.startswith('market:reject:'))
 async def market_reject(c: CallbackQuery):
  seller = team(c.from_user.id)
  parts = c.data.split(':')
  if len(parts) != 4:
   return await c.answer('شناسه درخواست خرید نامعتبر است.', show_alert=True)
  try: listing_id = parse_bounded_int(parts[2], minimum=1, maximum=999_999_999_999)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  token = parts[3]
  if not seller:
   return await c.answer('فقط مدیر تیم فروشنده می‌تواند درخواست را رد کند.', show_alert=True)
  listing_before_reject = q('SELECT player,buyer_team FROM player_listings WHERE id=?', (listing_id,), True)
  reject_notice = (f'❌ درخواست خرید بازیکن «{html_escape(listing_before_reject["player"])}» توسط تیم فروشنده رد شد. آگهی دوباره در بازار فعال است.' if listing_before_reject else None)
  try:
   rejected = store.reject_or_withdraw(
    listing_id, token, seller_team=seller['id'], seller_tg=c.from_user.id,
    notification_body=reject_notice,
   )
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  await process_outbox_ids(rejected.get('chat_outbox_ids', []))
  await safe_answer(c.message, pe('✅ درخواست خرید رد شد و آگهی دوباره فعال است.'))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear rejected purchase keyboard', exc_info=True)
  await c.answer('درخواست خرید رد شد و آگهی دوباره فعال شد.')

 @dp.callback_query(F.data.startswith('market:withdraw:'))
 async def market_withdraw(c: CallbackQuery):
  parts = c.data.split(':')
  if len(parts) != 4:
   return await c.answer('شناسه درخواست خرید نامعتبر است.', show_alert=True)
  try: listing_id = parse_bounded_int(parts[2], minimum=1, maximum=999_999_999_999)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  token = parts[3]
  listing_before_withdraw = q('SELECT player,seller_team FROM player_listings WHERE id=?', (listing_id,), True)
  withdraw_notice = (f'ℹ️ درخواست خرید بازیکن «{html_escape(listing_before_withdraw["player"])}» توسط خریدار پس گرفته شد؛ آگهی همچنان فعال است.' if listing_before_withdraw else None)
  try:
   withdrawn = store.reject_or_withdraw(
    listing_id, token, buyer_tg=c.from_user.id,
    notification_body=withdraw_notice,
   )
  except ValueError as exc:
   return await c.answer(str(exc), show_alert=True)
  await process_outbox_ids(withdrawn.get('chat_outbox_ids', []))
  await safe_answer(c.message, pe('✅ درخواست خرید لغو شد.'))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear withdrawn purchase keyboard', exc_info=True)
  await c.answer('درخواست خرید لغو شد.')

 @dp.callback_query(F.data.startswith('market:remove:'))
 async def market_remove(c: CallbackQuery):
  seller = team(c.from_user.id)
  try: listing_id = parse_bounded_int(c.data.rsplit(':', 1)[1], minimum=1, maximum=999_999_999_999)
  except ValueError: return await c.answer('شناسه آگهی نامعتبر است.', show_alert=True)
  listing = q('SELECT * FROM player_listings WHERE id=?', (listing_id,), True)
  if not listing or not seller or seller['id'] != listing['seller_team']:
   return await c.answer('فقط تیم ثبت‌کننده می‌تواند آگهی را حذف کند.', show_alert=True)
  cur = q("UPDATE player_listings SET status='cancelled',request_token=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='active'", (listing_id,))
  if cur != 1:
   return await c.answer('این آگهی دیگر فعال نیست.', show_alert=True)
  await edit_listing_channel(listing, 'لغو شد')
  await safe_answer(c.message, pe('✅ آگهی از بازار حذف شد.'))
  try: await c.message.edit_reply_markup(reply_markup=None)
  except Exception: logging.debug('Could not clear removed listing keyboard', exc_info=True)
  await c.answer('آگهی از بازار حذف شد و وضعیت آن در کانال اصلاح شد.')
 @dp.callback_query(F.data=='stats')
 async def stats(c: CallbackQuery):
  if not allowed(c.from_user.id):return await c.answer('⛔️ شما مجاز به استفاده از این بخش نیستید.',show_alert=True)
  await safe_answer(c.message, pe(f"📰 آمار\n📊 تیم‌ها: {q('SELECT COUNT(*) n FROM teams WHERE active=1',one=True)['n']}\n🤝 قراردادهای نهایی: {q('SELECT COUNT(*) n FROM deals WHERE status=\"completed\"',one=True)['n']}")); await c.answer()

 @dp.callback_query()
 async def callback_fallback(c: CallbackQuery):
  await c.answer('این دکمه دیگر معتبر نیست؛ لطفاً منو را دوباره باز کنید.', show_alert=False)

 @dp.message()
 async def fallback(m: Message):
  if not allowed(m.from_user.id):return await safe_answer(m, pe('⛔ دسترسی شما ثبت نشده است.'))
  await safe_answer(m, pe('⚽️ لطفاً از منوی ربات استفاده فرمایید.'))

 async def health_handler(request):
  try:
   d.execute('SELECT 1').fetchone()
   return web.json_response({'status': 'ok', 'database': 'ok'})
  except Exception:
   logging.exception('Health check database query failed')
   return web.json_response({'status': 'error', 'database': 'unavailable'}, status=503)

 app=web.Application()
 app.router.add_get('/',lambda r:web.Response(text='OK'))
 app.router.add_get('/health',health_handler)
 runner=web.AppRunner(app)
 await runner.setup()
 await web.TCPSite(runner,'0.0.0.0',int(os.getenv('PORT','10000'))).start()
 await bot.delete_webhook(drop_pending_updates=False)
 await verify_channel_access()
 try:
  configured_ids = [str(value) for value in TEAM_LOGOS.values()] + [str(value) for value in CUSTOM_EMOJIS.values()]
  valid_ids, invalid_ids = await _verify_custom_emoji_batch(configured_ids)
  INVALID_CUSTOM_EMOJI_IDS.update(invalid_ids)
  if invalid_ids:
   invalid_names = [name for name, value in TEAM_LOGOS.items() if str(value) in invalid_ids]
   logging.error('Telegram reports %s invalid Premium Emoji IDs. Affected teams use ⚽ fallback: %s',
                 len(invalid_ids), ', '.join(invalid_names) or 'UI icons')
  else:
   logging.info('Telegram verified all %s configured Premium Emoji IDs.', len(valid_ids))
 except Exception:
  logging.warning('Could not pre-verify Premium Emoji IDs at startup; /checkemojis can retry.', exc_info=True)
 q("UPDATE notification_outbox SET status='pending',next_attempt_at=CURRENT_TIMESTAMP WHERE status='sending'")
 outbox_task = asyncio.create_task(outbox_worker(), name='notification-outbox-worker')
 logging.info('Starting Telegram polling; registered update types: %s', dp.resolve_used_update_types())
 try:
  await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
 finally:
  outbox_task.cancel()
  try: await outbox_task
  except asyncio.CancelledError: pass
  await runner.cleanup()
  await dp.storage.close()
  d.close()
  await bot.session.close()

if __name__=='__main__': asyncio.run(main())