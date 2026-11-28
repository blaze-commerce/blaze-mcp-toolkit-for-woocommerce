#!/usr/bin/env bash
# Host-side, anonymous REST probe (the HTTP half of tests/Integration/test-input-schema.php).
# For every Blaze and bundled ability it calls the Abilities API run endpoint with no credentials
# and an unknown input key, over real HTTP from the host:
#   - the no-input abilities (access-check, store-profile, readiness-score, recommendations) must
#     answer 400 ability_invalid_input; with no input they must answer 401 or 403 (permission);
#   - an ability with a closed schema (additionalProperties: false) must answer 400;
#   - no ability may answer 5xx, and the site's debug.log must gain no PHP fatal error.
# Read-only: it changes nothing on the site. Must run under bash 3.2 (macOS /bin/bash).
#   bash tests/Integration/rest-probe-curl.sh
set -uo pipefail
# WPE: the wp-env binary (the matrix runner sets it; default npx wp-env).
wp() { ${WPE:-npx wp-env} run cli wp "$@" 2>/dev/null; }
if ! wp plugin is-active blaze-mcp-toolkit-for-woocommerce; then
	echo "FAIL  blaze-mcp-toolkit-for-woocommerce is not active (or wp-env is not running)"
	exit 1
fi
home=$(wp option get home | tr -d '\r' | grep '^http' | tail -1)
if [ -z "$home" ]; then
	echo "FAIL  could not read the site URL"
	exit 1
fi
# One line per ability: ABILITY <name>|<closed|open>
abilities=$(wp eval 'foreach ( wp_get_abilities() as $a ) { $n = $a->get_name(); if ( 0 === strpos( $n, "blaze-mcp-toolkit/" ) || 0 === strpos( $n, "wc-analytics/" ) ) { $s = $a->get_input_schema(); echo "ABILITY " . $n . "|" . ( false === ( $s["additionalProperties"] ?? null ) ? "closed" : "open" ) . "\n"; } }' | tr -d '\r' | grep '^ABILITY ' | sed 's/^ABILITY //' | sort)
log_size() {
	wp eval '$f = WP_CONTENT_DIR . "/debug.log"; clearstatcache(); echo "SIZE " . ( file_exists( $f ) ? filesize( $f ) : 0 ) . "\n";' | tr -d '\r' | grep '^SIZE ' | sed 's/^SIZE //' | tail -1
}
before=$(log_size)
[ -n "$before" ] || before=0
body=$(mktemp "${TMPDIR:-/tmp}/blzmcp-probe.XXXXXX")
trap 'rm -f "$body"' EXIT
probe() { # url -> http code; the body is left in $body
	curl -sS -o "$body" -w '%{http_code}' --max-time 60 "$1" 2>/dev/null || echo 000
}
fail=0
count=0
no_input=0
while IFS='|' read -r name kind; do
	[ -n "$name" ] || continue
	count=$((count + 1))
	base="$home/?rest_route=/wp-abilities/v1/abilities/$name/run"
	code=$(probe "$base&input%5Bblzmcp_probe%5D=1")
	case "$name" in
	blaze-mcp-toolkit/access-check | blaze-mcp-toolkit/store-profile | blaze-mcp-toolkit/readiness-score | blaze-mcp-toolkit/recommendations)
		no_input=$((no_input + 1))
		if [ "$code" == 400 ] && grep -q '"code":"ability_invalid_input"' "$body"; then
			echo "PASS  anonymous $name with an unknown input key: 400 ability_invalid_input"
		else
			echo "FAIL  anonymous $name with an unknown input key: http=$code $(head -c 160 "$body")"
			fail=1
		fi
		code=$(probe "$base")
		if [ "$code" == 401 ] || [ "$code" == 403 ]; then
			echo "PASS  anonymous $name with no input: $code (permission)"
		else
			echo "FAIL  anonymous $name with no input: http=$code (want 401 or 403)"
			fail=1
		fi
		;;
	*)
		if [ "$kind" == closed ] && [ "$code" != 400 ]; then
			echo "FAIL  anonymous $name (closed schema) with an unknown input key: http=$code (want 400)"
			fail=1
		elif [ "$code" == 000 ] || [ "$code" -ge 500 ]; then
			echo "FAIL  anonymous $name with an unknown input key: http=$code"
			fail=1
		else
			echo "PASS  anonymous $name with an unknown input key: $code"
		fi
		;;
	esac
done <<<"$abilities"
[ "$count" -ge 14 ] || { echo "FAIL  only $count abilities probed"; fail=1; }
# Standing aside (WooCommerce for Claude active) registers only access-check of the four.
[ "$no_input" -ge 1 ] || { echo "FAIL  no no-input ability was probed"; fail=1; }
after=$(log_size)
[ -n "$after" ] || after=0
fatals=$(wp eval "\$f = WP_CONTENT_DIR . '/debug.log'; \$s = ( file_exists( \$f ) && filesize( \$f ) > $before ) ? (string) file_get_contents( \$f, false, null, $before ) : ''; echo 'FATALS ' . preg_match_all( '/PHP Fatal error|stdClass as array/', \$s ) . \"\\n\";" | tr -d '\r' | grep '^FATALS ' | sed 's/^FATALS //' | tail -1)
if [ "${fatals:-x}" == 0 ]; then
	echo "PASS  debug.log gained no PHP fatal error during the probe ($count abilities, log $before -> $after bytes)"
else
	echo "FAIL  debug.log gained ${fatals:-an unknown number of} PHP fatal error lines during the probe"
	fail=1
fi
exit $fail
