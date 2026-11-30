"""Store-side operations for the API smoke, run through WP-CLI on the test store.

SMOKE_WP_CLI names a command that runs WP-CLI on the store with the arguments it is given and
passes stdin through (for example `wp --path=/var/www/html`, or a wrapper that runs it over SSH
inside the site's container). Session cookies come back into memory only and are registered with the
redactor at once; WP-CLI errors are reported by exit code and a redacted excerpt.

The card-testing fixture is tests/matrix/card-testing-fixture.php, piped to `wp eval-file -`, so
the store needs no copy of the repository. Test stores only: the fixture writes orders.

Everything the run changes is snapshotted first and restored to that snapshot: the smoke user's
diagnostics capability (granted, denied or absent), the Easy MCP AI tool list, and the user's
WordPress sessions and this OAuth client's MCP sessions (only the ones the run created are removed).
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import zipfile
from pathlib import Path

from redact import REDACTOR, ex

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "tests" / "matrix" / "card-testing-fixture.php"
DIAG_CAP = "blzmcp_view_diagnostics"
FIXTURE_LEFT = ("ORDERS_LEFT", "LOGS_LEFT", "SAVED_LEFT")
CLEANUP_LEFT = ("STATS_LEFT", "IMPORT_JOBS_LEFT")
OURS = ("blaze-mcp-toolkit/", "wc-analytics/")
# The options the card-testing fixture saves and sets (BLZMCP_CARDFX_SETTINGS); the self-test pins this list to the fixture.
FIXTURE_OPTIONS = (
    "woocommerce_feature_rate_limit_checkout_enabled",
    "woocommerce_feature_order_attribution_enabled",
    "woocommerce_logs_default_handler",
    "woocommerce_logs_logging_enabled",
    "woocommerce_logs_level_threshold",
)


class StoreError(RuntimeError):
    pass


def _php_str(s: str) -> str:
    """A PHP single-quoted string literal."""
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def fixture_identity() -> str:
    return hashlib.sha256(FIXTURE.read_bytes()).hexdigest()


class Store:
    def __init__(self, wp_cli: str, login: str, slug: str = "blaze-mcp-toolkit-for-woocommerce", timeout: int = 300):
        if not wp_cli:
            raise StoreError("SMOKE_WP_CLI is not set")
        self.prefix = shlex.split(wp_cli)
        self.login = login
        self.slug = slug
        self.timeout = timeout

    # -- plumbing ---------------------------------------------------------------------------

    def run(self, *args: str, stdin: str | None = None, user: str | None = None) -> str:
        cmd = [*self.prefix, *args]
        if user:
            cmd.append(f"--user={user}")
        try:
            p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise StoreError(f"wp {args[0]} timed out after {self.timeout}s") from None
        if p.returncode != 0:
            raise StoreError(f"wp {args[0]} failed (exit {p.returncode}): {ex(p.stderr.strip(), 200, tail=True)}")
        return p.stdout

    def eval(self, php: str, user: str | None = None) -> str:
        return self.run("eval", php, user=user)

    def eval_json(self, php: str, user: str | None = None):
        out = self.eval(php, user=user).strip().splitlines()
        if not out:
            raise StoreError("wp eval returned nothing")
        return json.loads(out[-1])

    def fixture(self, command: str) -> dict[str, str]:
        out = self.run("eval-file", "-", command, stdin=FIXTURE.read_text())
        vals: dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line and line.split("=", 1)[0].isupper():
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
        return vals

    @staticmethod
    def zero(vals: dict[str, str], keys) -> tuple[bool, str]:
        """Every named remnant field is present and 0 (a missing field is never read as zero)."""
        missing = [k for k in keys if k not in vals]
        nonzero = {k: vals[k] for k in keys if k in vals and vals[k] != "0"}
        ok = not missing and not nonzero
        return ok, ", ".join(f"{k}={vals.get(k, 'missing')}" for k in keys)

    def option_snapshot(self, names=FIXTURE_OPTIONS) -> dict:
        """Each option's raw state: absent, or present with its value (compared before and after the run)."""
        return self.eval_json(
            f"$names = json_decode( {_php_str(json.dumps(list(names)))}, true ); $out = array(); $absent = '__blzmcp_absent__';"
            " foreach ( $names as $n ) { $v = get_option( $n, $absent ); $out[ $n ] = ( $absent === $v ) ? array( 'present' => false ) : array( 'present' => true, 'value' => $v ); }"
            " echo wp_json_encode( $out );"
        )

    # -- the smoke user ---------------------------------------------------------------------

    def _user(self) -> str:
        return f"$u = get_user_by( 'login', {_php_str(self.login)} ); if ( ! $u ) {{ echo wp_json_encode( array( 'exists' => false ) ); return; }}"

    def user_check(self) -> dict:
        return self.eval_json(
            self._user()
            + " echo wp_json_encode( array( 'exists' => true, 'id' => $u->ID, 'roles' => array_values( $u->roles ),"
            " 'manage_woocommerce' => user_can( $u, 'manage_woocommerce' ), 'manage_options' => user_can( $u, 'manage_options' ),"
            f" 'diagnostics' => user_can( $u, '{DIAG_CAP}' ) ) );"
        )

    def diag_state(self) -> dict:
        """The user-level capability entry (granted / denied / absent) and whether the user can view diagnostics."""
        return self.eval_json(
            self._user()
            + f" $c = $u->caps; $s = array_key_exists( '{DIAG_CAP}', $c ) ? ( $c['{DIAG_CAP}'] ? 'granted' : 'denied' ) : 'absent';"
            f" echo wp_json_encode( array( 'entry' => $s, 'can' => user_can( $u, '{DIAG_CAP}' ) ) );"
        )

    def set_diag_entry(self, entry: str) -> dict:
        """Set the user-level entry to granted, denied or absent, clear the toolkit cache, return the new state."""
        op = {"granted": f"$u->add_cap( '{DIAG_CAP}', true );", "denied": f"$u->add_cap( '{DIAG_CAP}', false );",
              "absent": f"$u->remove_cap( '{DIAG_CAP}' );"}[entry]
        self.eval(self._user() + " " + op + " echo 'ok';")
        self.fixture("clear-cache")
        return self.diag_state()

    def session_cookie(self, ttl: int = 1800) -> tuple[str, str]:
        """A logged_in cookie for the smoke user, valid `ttl` seconds (a session token is created for it)."""
        out = dict(l.split("=", 1) for l in self.eval(
            self._user() + f" $exp = time() + {int(ttl)};"
            " echo 'NAME=', LOGGED_IN_COOKIE, PHP_EOL, 'VALUE=', wp_generate_auth_cookie( $u->ID, $exp, 'logged_in' ), PHP_EOL;"
        ).splitlines() if "=" in l)
        if not out.get("NAME") or not out.get("VALUE"):
            raise StoreError("could not mint a session cookie for the smoke user")
        REDACTOR.register(out["VALUE"])
        return out["NAME"], out["VALUE"]

    def sessions(self, oauth_client_id: str) -> dict:
        """The user's WordPress session keys and this OAuth client's MCP sessions (application passwords)."""
        cid = _php_str(oauth_client_id or "")
        return self.eval_json(
            self._user()
            + " $t = get_user_meta( $u->ID, 'session_tokens', true ); $keys = is_array( $t ) ? array_keys( $t ) : array(); $mcp = array();"
            " foreach ( WP_Application_Passwords::get_user_application_passwords( $u->ID ) as $p ) {"
            f"   if ( {cid} !== '' && isset( $p['app_id'] ) && $p['app_id'] === {cid} ) {{ $mcp[] = $p['uuid']; }} }}"
            " echo wp_json_encode( array( 'wp' => $keys, 'mcp' => $mcp ) );"
        )

    def end_run_sessions(self, oauth_client_id: str, baseline: dict) -> dict:
        """Remove only the WordPress and MCP sessions created since `baseline`; report what is left."""
        keep_wp = json.dumps(baseline.get("wp", []))
        keep_mcp = json.dumps(baseline.get("mcp", []))
        cid = _php_str(oauth_client_id or "")
        php = (
            self._user()
            + f" $keep = json_decode( {_php_str(keep_wp)}, true ); $keep_mcp = json_decode( {_php_str(keep_mcp)}, true );"
            " $t = get_user_meta( $u->ID, 'session_tokens', true ); $t = is_array( $t ) ? $t : array(); $wp_removed = 0;"
            " foreach ( array_keys( $t ) as $k ) { if ( ! in_array( $k, $keep, true ) ) { unset( $t[ $k ] ); $wp_removed++; } }"
            " if ( $t ) { update_user_meta( $u->ID, 'session_tokens', $t ); } else { delete_user_meta( $u->ID, 'session_tokens' ); }"
            " $mcp_removed = 0; $mcp_left = 0;"
            " foreach ( WP_Application_Passwords::get_user_application_passwords( $u->ID ) as $p ) {"
            f"   if ( {cid} === '' || ! isset( $p['app_id'] ) || $p['app_id'] !== {cid} ) {{ continue; }}"
            "   if ( in_array( $p['uuid'], $keep_mcp, true ) ) { $mcp_left++; continue; }"
            "   WP_Application_Passwords::delete_application_password( $u->ID, $p['uuid'] ); $mcp_removed++; }"
            " $after = get_user_meta( $u->ID, 'session_tokens', true );"
            " echo wp_json_encode( array( 'wp_removed' => $wp_removed, 'wp_left' => is_array( $after ) ? count( $after ) : 0,"
            "   'wp_baseline' => count( $keep ), 'mcp_removed' => $mcp_removed, 'mcp_left' => $mcp_left, 'mcp_baseline' => count( $keep_mcp ) ) );"
        )
        return self.eval_json(php)

    # -- Easy MCP AI tool ticks ---------------------------------------------------------------

    def easy_ticks(self):
        return self.eval_json("echo wp_json_encode( get_option( 'easy_mcp_ai_enabled_abilities', null ) );")

    def set_easy_ticks(self, value) -> None:
        if value is None:
            self.eval("delete_option( 'easy_mcp_ai_enabled_abilities' );")
            return
        self.run("eval", "update_option( 'easy_mcp_ai_enabled_abilities', json_decode( file_get_contents( 'php://stdin' ), true ) );", stdin=json.dumps(value))

    # -- what is installed --------------------------------------------------------------------

    def versions(self) -> dict:
        plugins = json.loads(self.run("plugin", "list", "--fields=name,status,version", "--format=json"))
        core = self.run("core", "version").strip()
        php = self.eval("echo PHP_VERSION;").strip()
        return {"wordpress": core, "php": php, "plugins": {p["name"]: f"{p['version']} ({p['status']})" for p in plugins}}

    def toolkit_abilities(self) -> list[str]:
        """Every registered ability of the toolkit and its bundled Analytics tools."""
        return self.eval_json(
            "$n = array(); foreach ( wp_get_abilities() as $a ) { $x = $a->get_name();"
            " if ( 0 === strpos( $x, 'blaze-mcp-toolkit/' ) || 0 === strpos( $x, 'wc-analytics/' ) ) { $n[] = $x; } } sort( $n ); echo wp_json_encode( $n );"
        )

    def installed_tree(self) -> dict[str, str]:
        return self.eval_json(
            f"$root = WP_PLUGIN_DIR . '/{self.slug}'; $out = array();"
            " $it = new RecursiveIteratorIterator( new RecursiveDirectoryIterator( $root, FilesystemIterator::SKIP_DOTS ) );"
            " foreach ( $it as $f ) { if ( $f->isFile() ) { $out[ substr( $f->getPathname(), strlen( $root ) + 1 ) ] = hash_file( 'sha256', $f->getPathname() ); } }"
            " ksort( $out ); echo wp_json_encode( $out );"
        )

    def matches_zip(self, zip_path: str) -> tuple[bool, str]:
        """Installed plugin files equal the candidate zip's files, byte for byte."""
        want: dict[str, str] = {}
        with zipfile.ZipFile(zip_path) as z:
            for info in z.infolist():
                if info.is_dir() or not info.filename.startswith(self.slug + "/"):
                    continue
                want[info.filename[len(self.slug) + 1 :]] = hashlib.sha256(z.read(info)).hexdigest()
        have = self.installed_tree()
        missing = sorted(set(want) - set(have))
        extra = sorted(set(have) - set(want))
        diff = sorted(k for k in set(want) & set(have) if want[k] != have[k])
        ok = bool(want) and not (missing or extra or diff)
        detail = f"{len(want)} files identical" if ok else f"missing {missing[:5]}, extra {extra[:5]}, different {diff[:5]}"
        return ok, detail

    # -- the card-testing check as the store answers it directly ------------------------------

    def card_direct(self) -> dict:
        return self.eval_json(
            "$r = \\Blaze\\McpToolkit\\Abilities\\CardTesting::execute( array() );"
            " if ( is_wp_error( $r ) ) { echo wp_json_encode( array( 'error' => $r->get_error_code() ) ); return; }"
            " $a = array(); foreach ( $r['assessments'] as $x ) { if ( null !== $x['method_id'] ) { $a[] = array( 'method' => $x['method_id'], 'scope' => $x['origin_scope'], 'verdict' => $x['verdict'], 'activity' => $x['activity'] ); } }"
            " echo wp_json_encode( array( 'verdict' => $r['verdict'], 'activity' => $r['activity'], 'since_hours' => $r['since_hours'], 'assessments' => $a ) );",
            user=self.login,
        )
