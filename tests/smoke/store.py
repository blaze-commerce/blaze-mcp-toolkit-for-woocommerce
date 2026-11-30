"""Store-side operations for the API smoke, run through WP-CLI on the test store.

SMOKE_WP_CLI names a command that runs WP-CLI on the store with the arguments it is given and
passes stdin through (for example `wp --path=/var/www/html`, or a wrapper that runs it over SSH
inside the site's container). Nothing here prints a credential: session cookies come back into
memory only.

The card-testing fixture is tests/matrix/card-testing-fixture.php, piped to `wp eval-file -`, so
the store needs no copy of the repository. Test stores only: the fixture writes orders.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "tests" / "matrix" / "card-testing-fixture.php"
DIAG_CAP = "blzmcp_view_diagnostics"


class StoreError(RuntimeError):
    pass


def _php_str(s: str) -> str:
    """A PHP single-quoted string literal."""
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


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
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=self.timeout)
        if p.returncode != 0:
            raise StoreError(f"wp {args[0]} failed (exit {p.returncode}): {p.stderr.strip()[-300:]}")
        return p.stdout

    def eval(self, php: str, user: str | None = None) -> str:
        return self.run("eval", php, user=user)

    def fixture(self, command: str) -> dict[str, str]:
        out = self.run("eval-file", "-", command, stdin=FIXTURE.read_text())
        vals: dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line and line.split("=", 1)[0].isupper():
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
        return vals

    # -- the smoke user ---------------------------------------------------------------------

    def user_check(self) -> dict:
        php = (
            f"$u = get_user_by( 'login', {_php_str(self.login)} ); if ( ! $u ) {{ echo wp_json_encode( array( 'exists' => false ) ); return; }}"
            f" echo wp_json_encode( array( 'exists' => true, 'id' => $u->ID, 'roles' => array_values( $u->roles ),"
            f" 'manage_woocommerce' => user_can( $u, 'manage_woocommerce' ), 'manage_options' => user_can( $u, 'manage_options' ),"
            f" 'diagnostics' => user_can( $u, '{DIAG_CAP}' ) ) );"
        )
        return json.loads(self.eval(php).strip().splitlines()[-1])

    def set_diagnostics(self, on: bool) -> bool:
        """Grant or explicitly deny the toolkit's diagnostics capability for the smoke user, then clear the toolkit cache."""
        php = (
            f"$u = get_user_by( 'login', {_php_str(self.login)} ); $u->add_cap( '{DIAG_CAP}', {'true' if on else 'false'} );"
            f" echo user_can( $u, '{DIAG_CAP}' ) ? 'on' : 'off';"
        )
        state = self.eval(php).strip().splitlines()[-1]
        self.fixture("clear-cache")
        if (state == "on") != on:
            raise StoreError(f"diagnostics for the smoke user stayed {state}")
        return on

    def session_cookie(self, ttl: int = 1200) -> tuple[str, str]:
        """A logged_in cookie for the smoke user, valid `ttl` seconds (a session token is created for it)."""
        php = (
            f"$u = get_user_by( 'login', {_php_str(self.login)} ); $exp = time() + {int(ttl)};"
            " echo 'NAME=', LOGGED_IN_COOKIE, PHP_EOL, 'VALUE=', wp_generate_auth_cookie( $u->ID, $exp, 'logged_in' ), PHP_EOL;"
        )
        out = dict(l.split("=", 1) for l in self.eval(php).splitlines() if "=" in l)
        if not out.get("NAME") or not out.get("VALUE"):
            raise StoreError("could not mint a session cookie for the smoke user")
        return out["NAME"], out["VALUE"]

    def end_sessions(self, oauth_client_id: str | None) -> dict:
        """Destroy the smoke user's WordPress sessions and the MCP OAuth sessions this client left."""
        cid = _php_str(oauth_client_id or "")
        php = (
            f"$u = get_user_by( 'login', {_php_str(self.login)} ); WP_Session_Tokens::get_instance( $u->ID )->destroy_all(); $n = 0;"
            f" foreach ( WP_Application_Passwords::get_user_application_passwords( $u->ID ) as $p ) {{"
            f"   if ( {cid} !== '' && isset( $p['app_id'] ) && $p['app_id'] === {cid} ) {{ WP_Application_Passwords::delete_application_password( $u->ID, $p['uuid'] ); $n++; }} }}"
            " echo wp_json_encode( array( 'wp_sessions_left' => count( WP_Session_Tokens::get_instance( $u->ID )->get_all() ), 'mcp_sessions_removed' => $n ) );"
        )
        return json.loads(self.eval(php).strip().splitlines()[-1])

    # -- Easy MCP AI tool ticks ---------------------------------------------------------------

    def easy_ticks(self) -> list | None:
        out = self.eval("echo wp_json_encode( get_option( 'easy_mcp_ai_enabled_abilities', null ) );").strip().splitlines()[-1]
        return json.loads(out)

    def set_easy_ticks(self, value: list | None) -> None:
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

    def installed_tree(self) -> dict[str, str]:
        php = (
            f"$root = WP_PLUGIN_DIR . '/{self.slug}'; $out = array();"
            " $it = new RecursiveIteratorIterator( new RecursiveDirectoryIterator( $root, FilesystemIterator::SKIP_DOTS ) );"
            " foreach ( $it as $f ) { if ( $f->isFile() ) { $out[ substr( $f->getPathname(), strlen( $root ) + 1 ) ] = hash_file( 'sha256', $f->getPathname() ); } }"
            " ksort( $out ); echo wp_json_encode( $out );"
        )
        return json.loads(self.eval(php).strip().splitlines()[-1])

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
        ok = not (missing or extra or diff)
        detail = f"{len(want)} files identical" if ok else f"missing {missing[:5]}, extra {extra[:5]}, different {diff[:5]}"
        return ok, detail

    # -- the card-testing check as the store answers it directly ------------------------------

    def card_direct(self) -> dict:
        php = (
            "$r = \\Blaze\\McpToolkit\\Abilities\\CardTesting::execute( array() );"
            " if ( is_wp_error( $r ) ) { echo wp_json_encode( array( 'error' => $r->get_error_code() ) ); return; }"
            " $a = array(); foreach ( $r['assessments'] as $x ) { if ( null !== $x['method_id'] ) { $a[] = array( 'method' => $x['method_id'], 'scope' => $x['origin_scope'], 'verdict' => $x['verdict'], 'activity' => $x['activity'] ); } }"
            " $p = array(); foreach ( $r['protection'] as $x ) { $p[] = array( 'id' => $x['id'], 'state' => $x['protection_state'], 'enforcement' => $x['enforcement'] ); }"
            " echo wp_json_encode( array( 'verdict' => $r['verdict'], 'activity' => $r['activity'], 'coverage' => $r['coverage'], 'assessments' => $a, 'protection' => $p ) );"
        )
        return json.loads(self.eval(php, user=self.login).strip().splitlines()[-1])
