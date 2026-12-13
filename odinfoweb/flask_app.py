"""
Main entrypoint for the application.

- Uses the ODInfo facade object for all queries and actions.
- Knows the routing, the templates to use, which facade calls to make and which data to pass to a template.
- Initializes Flask plugins: Flask_SQLAlchemy, Flask_Login

"""

import os
import sys
import logging
from functools import wraps
from pathlib import Path

import flask
from flask import Flask, g, request, render_template
from flask_login import LoginManager, login_user, login_required, current_user
from flask_sqlalchemy import SQLAlchemy

from odinfo.timeutils import current_od_time
from odinfoweb.forms import LoginForm
from odinfoweb.profiler import MODES, Profiler, overview_text, record_text

from odinfo.domain.models import Base
from odinfo.domain.refdata import TEMPLE_BONUS_PER_PERC, MAX_TEMPLE_BONUS, BUILD_TICKS, DAILY_LAND_BONUS, MAX_RANGE, MIN_RANGE
from odinfoweb.user import load_user_by_id, load_user_by_name, LOCAL_USER

from odinfo.config import (OP_CENTER_URL, WEB_PORT, NW_PERIODS, NW_DEFAULT_PERIOD,
                           NW_ROW_COUNTS, NW_UNCHANGED_DEFAULT, SECRET_FILE, load_secrets,
                           check_dirs_and_configs, get_config, executable_path, write_secrets,
                           login_enabled, INSTANCE_DIR, OPS_WINDOW_HOURS, POTENTIAL_THREAT_MARGIN,
                           REF_DATA_OVERRIDE_DIR, REF_DATA_ARCHIVE_DIR, refdata_read_path)
from odinfo.facade.cache import FacadeCache
from odinfo.facade.odinfo import ODInfoFacade
from odinfo.facade.graphs import nw_history_graph, land_history_graph
from odinfo.exceptions import ODInfoException
from odinfo.repositories.game import GameRepository
from odinfo.services.od_api import database_url
from odinfo.services.refdata_service import RefDataService
from odinfo.services.report_service import format_span
from odinfoweb.viewmodels.dominfo import build_dominfo_vm
from odinfoweb.viewmodels.economy import build_economy_vm
from odinfoweb.viewmodels.opexplained import build_op_explained_vm
from odinfoweb.viewmodels.about import build_nw_tracker_vm, build_philosophy_vm, build_threats_explained_vm

# ---------------------------------------------------------------------- Flask

print("Checking directories and config files...")
problems = check_dirs_and_configs()
if problems:
    sys.exit('\n'.join(problems))
else:
    print("Config files OK")

# ---------------------------------------------------------------------- Flask

if getattr(sys, 'frozen', False):
    # When app is built with pyinstaller
    template_folder = os.path.join(sys._MEIPASS, 'templates')
    if not os.path.exists(template_folder):
        sys.exit(f"ERROR: PyInstaller bundle missing required templates folder at: {template_folder}")
    
    static_folder = os.path.join(sys._MEIPASS, 'static')
    # Static folder is optional, but if it doesn't exist, set to None
    if not os.path.exists(static_folder):
        static_folder = None
        print(f"WARNING: No static folder found in PyInstaller bundle at: {static_folder}")
    
    app = Flask('od-info', template_folder=template_folder, static_folder=static_folder)
else:
    # Regular Flask startup
    template_folder = './odinfoweb/templates'
    if not os.path.exists(template_folder):
        sys.exit(f"ERROR: Templates folder not found at: {template_folder}")
    
    static_folder = './odinfoweb/static'
    if not os.path.exists(static_folder):
        static_folder = None
        print(f"WARNING: No static folder found at: {static_folder}")
    
    app = Flask('od-info', template_folder=template_folder, static_folder=static_folder)

app.logger.setLevel(logging.DEBUG)

# ---------------------------------------------------------------------- flask_SQLAlchemy

db = SQLAlchemy(model_class=Base, session_options={"autoflush": False})
# The lib adds an "instance" folder to the URL so I have to take that into account.
db_url = database_url(get_config(), app.logger.warning)

print("Database URL:", db_url)
if db_url.startswith('sqlite:'):
    print("Note that the Flask_SQLAlchemy library inserts an 'instance' subdir into a sqlite Database URL.")

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_size": 20,
    "max_overflow": 10,
    "pool_timeout": 10,
    "pool_recycle": 280
}

db.init_app(app)
profiler = Profiler(Path(executable_path(INSTANCE_DIR)))
profiler.set_mode('off')
with app.app_context():
    db.create_all()
    profiler.attach(db.engine)

# ---------------------------------------------------------------------- flask_login

app.secret_key = load_secrets()['secret_key']
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"
login_manager.login_message = u"Please login"


@login_manager.user_loader
def load_user(user_id):
    return load_user_by_id(user_id)


if not login_enabled(load_secrets()):
    @login_manager.request_loader
    def load_local_user(_request):
        return LOCAL_USER


def admin_required(view):
    """Show a view to admin users only. For everybody else the page does not exist."""
    @wraps(view)
    @login_required
    def admin_view(*args, **kwargs):
        if not current_user.is_admin:
            flask.abort(404)
        return view(*args, **kwargs)
    return admin_view


# ---------------------------------------------------------------------- Facade Singleton

app.facade_cache = FacadeCache()


def facade() -> ODInfoFacade:
    _facade = getattr(g, '_facade', None)
    if not _facade:
        repo = GameRepository(db.session)
        _facade = g._facade = ODInfoFacade(get_config(), repo, app.facade_cache, on_wait=app.logger.warning)
    return _facade


# ---------------------------------------------------------------------- Template Context

@app.context_processor
def inject_config():
    """Inject config values into all templates."""
    return {'feature_toggles': get_config().feature_toggles}


@app.context_processor
def inject_times():
    """Inject the OD time and the time of the last update into all templates."""
    if not current_user.is_authenticated:
        return {}
    # The error page renders the sidebar too, so a failure here must not raise.
    try:
        time_last_update = facade().time_last_update()
        return {
            'current_time': current_od_time(as_str=True),
            'time_since_last_update': format_span(current_od_time() - time_last_update),
        }
    except Exception as e:
        app.logger.error("Could not read the time of the last update: %s", e, exc_info=e)
        return {'time_error': f"Could not read the last update: {e.__class__.__name__}"}


# ---------------------------------------------------------------------- Error Handlers

@app.errorhandler(ODInfoException)
def handle_odinfo_error(error):
    """Handle ODInfo-specific errors gracefully."""
    import traceback
    error_traceback = traceback.format_exc()

    app.logger.error("Error handling %s: %s", request.path, error, exc_info=error)


    # Try to render the appropriate template with error info
    # Use the referrer to determine which page to show
    template = 'odinfo-base.html'
    if request.endpoint:
        # Map endpoints to their templates
        template_map = {
            'overview': 'overview.html',
            'towncrier': 'towncrier.html',
            'stats': 'stats.html',
            'nw_tracker': 'nwtracker.html',
            'economy': 'economy.html',
            'ratios': 'ratios.html',
            'military': 'military.html',
            'realmies': 'realmies.html',
            'stealables': 'stealables.html',
        }
        template = template_map.get(request.endpoint, 'odinfo-base.html')
    
    return render_template(template,
                          error=error,
                          error_traceback=error_traceback), 500


@app.errorhandler(Exception)
def handle_general_error(error):
    """Handle all other errors gracefully."""
    # In debug mode, let Flask/Werkzeug handle it for better debugging
    if app.debug:
        raise

    import traceback
    error_traceback = traceback.format_exc()

    app.logger.error("Error handling %s: %s", request.path, error, exc_info=error)

    # Wrap the error in ODInfoException for consistent handling
    wrapped_error = ODInfoException(
        message=f"{error.__class__.__name__}: {str(error)}",
        details={'original_error': str(error)}
    )
    wrapped_error.__cause__ = error

    # Try to render the appropriate template with error info
    template = 'odinfo-base.html'
    if request.endpoint:
        # Map endpoints to their templates
        template_map = {
            'overview': 'overview.html',
            'towncrier': 'towncrier.html',
            'stats': 'stats.html',
            'nw_tracker': 'nwtracker.html',
            'economy': 'economy.html',
            'ratios': 'ratios.html',
            'military': 'military.html',
            'realmies': 'realmies.html',
            'stealables': 'stealables.html',
        }
        template = template_map.get(request.endpoint, 'odinfo-base.html')

    return render_template(template,
                          error=wrapped_error,
                          error_traceback=error_traceback), 500


# ---------------------------------------------------------------------- Flask Routes

@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico')


@app.route('/', methods=['GET', 'POST'])
@app.route('/dominfo/', methods=['GET', 'POST'])
@login_required
def overview():
    if request.method == 'POST':
        for k, v in request.form.items():
            if k.startswith('role.'):
                prefix, dom, old_role = k.split('.')
                if old_role != v:
                    facade().update_role(dom, v)
            elif k.startswith('name.'):
                prefix, dom, old_name = k.split('.', 2)
                if old_name != v:
                    facade().update_player(dom, v)
    return render_template('overview.html', doms=facade().dom_list())


@app.route('/pin/<int:domcode>', methods=['POST'])
@login_required
def pin(domcode: int):
    facade().update_pinned(domcode, request.form['pinned'] == 'true')
    return flask.redirect(request.form['next'])


@app.route('/refresh')
@login_required
def refresh():
    next_page = request.args.get('next', flask.url_for('overview'))
    if not next_page.startswith('/') or next_page.startswith('//'):
        flask.abort(400)
    facade().update_dom_index()
    facade().update_all()
    facade().update_realmies()
    facade().update_realms()
    facade().update_town_crier()
    return flask.redirect(next_page)


@app.route('/dominfo/<domcode>')
@app.route('/dominfo/<domcode>/<update>')
@login_required
def dominfo(domcode: int, update=None):
    if update == 'update':
        facade().update_single_dom(domcode)
        return flask.redirect(flask.url_for('dominfo', domcode=domcode))
    nw_history = facade().nw_history(domcode)
    dominion = facade().dominion(domcode)
    current_strength = facade().current_strength(dominion)
    paid_strength = facade().refine_paid_strength(dominion)
    strength_forecast = facade().strength_forecast(dominion)
    dom_vm = build_dominfo_vm(dominion, facade().my_dominion().realm, current_strength, paid_strength,
                              strength_forecast)
    return render_template(
        'dominfo.html',
        dom_vm=dom_vm,
        nw_history_graph=nw_history_graph(nw_history),
        land_history_graph=land_history_graph(nw_history),
        op_center_url=OP_CENTER_URL)


@app.route('/towncrier')
@login_required
def towncrier():
    return render_template('towncrier.html',
                            towncrier=facade().get_town_crier())


@app.route('/stats')
@login_required
def stats():
    if request.args.get('reload'):
        facade().reload_town_crier()
        return flask.redirect(flask.url_for('stats'))
    return render_template('stats.html',
                            stats=facade().award_stats())


@app.route('/nwtracker/<send>')
@app.route('/nwtracker')
@login_required
def nw_tracker(send=None):
    result_of_send = ''
    if send == 'send':
        result_of_send = f"Sent {facade().send_webhook_rule('networth')} networth tables"
    hours = request.args.get('hours', NW_DEFAULT_PERIOD, type=int)
    if hours not in NW_PERIODS:
        hours = NW_DEFAULT_PERIOD
    show = request.args.get('show', NW_UNCHANGED_DEFAULT, type=int)
    if show not in NW_ROW_COUNTS:
        show = NW_UNCHANGED_DEFAULT
    return render_template('nwtracker.html',
                           pinned_nw=facade().get_pinned_nw(since=hours),
                           top_nw=facade().get_top_nw(filter_zeroes=True, since=hours),
                           unchanged_nw=facade().get_unchanged_nw(top=show or None, since=hours),
                           without_delta=facade().count_without_delta(since=hours),
                           periods=NW_PERIODS,
                           row_counts=NW_ROW_COUNTS,
                           hours=hours,
                           show=show,
                           result_of_send=result_of_send)


@app.route('/economy')
@login_required
def economy():
    dom = facade().current_player_dominion()
    econ_vm = build_economy_vm(dom)
    return render_template('economy.html',
                           econ_vm=econ_vm,
                           op_center_url=OP_CENTER_URL)


@app.route('/ratios')
@login_required
def ratios():
    return render_template('ratios.html', doms=facade().ratio_list())


@app.route('/military', defaults={'versus_op': 0})
@app.route('/military/<int:versus_op>')
@login_required
def military(versus_op: int = 0):
    # The +Tmps columns are seen from a defender's side, so they need that defender's DP
    # bonus. Default to the player's own, but let them ask what a different one looks like.
    dp_bonus_arg = request.args.get('dp_bonus')
    defense_bonus = float(dp_bonus_arg) / 100 if dp_bonus_arg else facade().player_defense_bonus()
    dom_list = facade().military_list(defense_bonus, versus_op=versus_op, top=1000)
    return render_template('military.html',
                           doms=dom_list,
                           realms=sorted({dom.realm for dom in dom_list}),
                           my_realm=facade().my_dominion().realm,
                           ages=facade().all_doms_ops_age(),
                           top_op=facade().top_op(dom_list),
                           versus_op=versus_op,
                           dp_bonus_percent=round(defense_bonus * 100, 1),
                           temple_bonus_per_perc=TEMPLE_BONUS_PER_PERC,
                           max_temple_bonus_percent=round(MAX_TEMPLE_BONUS * 100),
                           current_day=facade().my_dominion().current_day)


@app.route('/about')
@login_required
def about():
    return render_template('about.html')


@app.route('/about/philosophy')
@login_required
def philosophy():
    return render_template('philosophy.html', vm=build_philosophy_vm())


@app.route('/about/op-explained')
@login_required
def op_explained():
    return render_template('op-explained.html', vm=build_op_explained_vm())


@app.route('/about/nw-tracker')
@login_required
def nw_tracker_explained():
    return render_template('nw-tracker-explained.html', vm=build_nw_tracker_vm())


@app.route('/about/threats')
@login_required
def threats_explained():
    return render_template('threats-explained.html', vm=build_threats_explained_vm())


@app.route('/realmies', methods=['GET', 'POST'])
@login_required
def realmies():
    if request.method == 'POST':
        for k, v in request.form.items():
            prefix, dom, old_name = k.split('.', 2)
            if old_name != v:
                facade().update_player(dom, v)
    return render_template('realmies.html',
                            realmies=facade().realmies_with_blops_info())


@app.route('/targets')
@login_required
def targets():
    realmies = facade().realmies()
    attacker_code = request.args.get('attacker', type=int, default=facade().my_dominion().code)
    attacker = facade().dominion(attacker_code)
    target_list = facade().targets(attacker)
    return render_template('targets.html',
                           targets=target_list,
                           realmies=realmies,
                           attacker=attacker,
                           min_range=MIN_RANGE,
                           max_range=MAX_RANGE,
                           realms=sorted({target.realm for target in target_list}),
                           my_realm=facade().my_dominion().realm)


@app.route('/threats')
@login_required
def threats():
    defender_code = request.args.get('defender', type=int, default=facade().my_dominion().code)
    min_range = request.args.get('min_range', type=float, default=MIN_RANGE)
    land_bonus_tick = request.args.get('land_bonus_tick', type=int)
    home_dp = request.args.get('home_dp', type=int)
    rows = facade().threats(defender_code, min_range, MAX_RANGE, land_bonus_tick, home_dp)
    return render_template('threats.html',
                           rows=rows,
                           realmies=[realmie for realmie in facade().realmies() if realmie.military],
                           defender=facade().dominion(defender_code),
                           min_range=min_range,
                           max_range=MAX_RANGE,
                           land_bonus_tick=land_bonus_tick,
                           home_dp=home_dp,
                           daily_land_bonus=DAILY_LAND_BONUS,
                           potential_margin=POTENTIAL_THREAT_MARGIN,
                           ticks=range(BUILD_TICKS + 1),
                           realms=sorted({row.realm for row in rows}))


@app.route('/stealables')
@login_required
def stealables():
    return render_template('stealables.html',
                           stealables = facade().stealables(),
                           ages=facade().all_doms_ops_age())


@app.route('/cleanup')
@login_required
def cleanup():
    deleted = facade().cleanup_old_ops()
    return render_template('cleanup.html', deleted=deleted, hours=OPS_WINDOW_HOURS)


SETTINGS_KEYS = ('api_key', 'username', 'password')


@app.route('/settings', methods=['GET', 'POST'])
@admin_required
def settings():
    saved = []
    if request.method == 'POST':
        # An empty field keeps the current value, so a masked secret never has to be typed again.
        changes = {key: request.form[key].strip() for key in SETTINGS_KEYS if request.form[key].strip()}
        write_secrets(executable_path(SECRET_FILE), changes)
        saved = sorted(changes)
    secrets = load_secrets()
    return render_template('settings.html',
                           saved=saved,
                           secrets=secrets,
                           is_set={key: key in secrets for key in SETTINGS_KEYS})


def webhooks_page(**results):
    return render_template('webhooks.html',
                           rules=facade().webhook_rules(),
                           default_webhook=facade().default_webhook(),
                           **results)


@app.route('/webhooks', methods=['GET', 'POST'])
@admin_required
def webhooks():
    if request.method == 'POST':
        # An empty field keeps the current value, as on the Settings page.
        if request.form['default_webhook'].strip():
            facade().set_default_webhook(request.form['default_webhook'].strip())
        facade().update_webhook_settings(request.form)
        return webhooks_page(saved=True)
    return webhooks_page()


@app.route('/webhooks/<rule>/send', methods=['POST'])
@admin_required
def webhook_send(rule: str):
    return webhooks_page(sent_rule=rule, sent_count=facade().send_webhook_rule(rule))


def refdata_service() -> RefDataService:
    """Reads the copy in use right now, so a write earlier in this process counts."""
    return RefDataService(read_dir=refdata_read_path(), write_dir=REF_DATA_OVERRIDE_DIR)


def refdata_page(**results):
    return render_template('refdata.html',
                           archives=[os.path.basename(a) for a in reversed(refdata_service().archives())],
                           **results)


@app.route('/refdata')
@admin_required
def refdata():
    return refdata_page()


@app.route('/refdata/check', methods=['POST'])
@admin_required
def refdata_check():
    return refdata_page(update=refdata_service().check())


@app.route('/refdata/apply', methods=['POST'])
@admin_required
def refdata_apply():
    service = refdata_service()
    archive = service.apply(service.check())
    return refdata_page(applied=os.path.basename(archive))


@app.route('/refdata/restore', methods=['POST'])
@admin_required
def refdata_restore():
    service = refdata_service()
    archive = os.path.join(REF_DATA_ARCHIVE_DIR, os.path.basename(request.form['archive']))
    replaced = service.restore(archive)
    return refdata_page(restored=request.form['archive'], replaced=os.path.basename(replaced))


@app.route('/reset', methods=['GET', 'POST'])
@admin_required
def reset():
    if request.method == 'POST':
        db.drop_all()
        db.create_all()
        facade().clear_cache()
    return render_template('reset.html', done=request.method == 'POST')


PROFILER_SKIPPED_PREFIXES = ('/static', '/profiler')


@app.before_request
def profile_begin():
    """A profiler fault goes to the log: it must not break the page of a player."""
    if not request.path.startswith(PROFILER_SKIPPED_PREFIXES):
        try:
            profiler.begin(request.method, request.path, request.query_string.decode())
        except Exception:
            app.logger.exception("The profiler failed to start on %s", request.path)


@app.after_request
def profile_end(response):
    if not request.path.startswith(PROFILER_SKIPPED_PREFIXES):
        try:
            profiler.end(response.status_code)
        except Exception:
            app.logger.exception("The profiler failed to store %s", request.path)
    return response


@app.route('/profiler')
@admin_required
def profiler_page():
    number = request.args.get('request', type=int)
    return render_template('profile.html',
                           summaries=profiler.summaries(),
                           records=profiler.records()[:50],
                           selected=profiler.record(number) if number else None,
                           mode=profiler.mode,
                           modes=MODES,
                           row_counts=facade().table_row_counts(),
                           window_hours=OPS_WINDOW_HOURS)


@app.route('/profiler/text')
@admin_required
def profiler_text():
    number = request.args.get('request', type=int)
    if number:
        record = profiler.record(number)
        if record is None:
            flask.abort(404)
        text = record_text(record)
    else:
        text = overview_text(profiler.summaries(), profiler.records(), facade().table_row_counts(),
                             OPS_WINDOW_HOURS, profiler.mode)
    return flask.Response(text, mimetype='text/plain')


@app.route('/profiler/mode', methods=['POST'])
@admin_required
def profiler_mode():
    profiler.set_mode(request.form['mode'])
    return flask.redirect(flask.url_for('profiler_page'))


@app.route('/profiler/clear', methods=['POST'])
@admin_required
def profiler_clear():
    profiler.clear()
    return flask.redirect(flask.url_for('profiler_page'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm(request.form)
    if (request.method == 'POST') and form.validate():
        user = load_user_by_name(form.username.data)
        if user:
            if user.password == form.password.data:
                print("Authenticated", user.name)
                login_user(user)
            else:
                print("Could not authenticate", user.name)
        else:
            print("Could find user with name", form.username.data)

        flask.flash('Logged in successfully.')

        next = flask.request.args.get('next')
        # url_has_allowed_host_and_scheme should check if the url is safe
        # for redirects, meaning it matches the request host.
        # See Django's url_has_allowed_host_and_scheme for an example.
        # if not url_has_allowed_host_and_scheme(next, request.host):
        #     return flask.abort(400)

        return flask.redirect(next or flask.url_for('overview'))
    return flask.render_template('login.html', form=form)


@app.teardown_appcontext
def teardown_app(exception):
    facade = getattr(g, '_facade', None)
    if facade:
        facade.teardown()


if __name__ == '__main__':
    print(f"Starting Server on http://localhost:{WEB_PORT} ...")
    app.run(port=WEB_PORT)
