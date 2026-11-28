<?php
/**
 * Input validation for every Blaze ability, in process: the published schemas as core reads them,
 * direct execute() calls and REST run requests (anonymous and as an administrator).
 *
 * The no-input abilities (access-check and the bundled store-profile, readiness-score and
 * recommendations) must reject an unknown input key with ability_invalid_input (HTTP 400) and keep
 * running with no input. No ability may answer any input with a PHP error or a 5xx. The host-side
 * half (real HTTP, anonymous) is tests/Integration/rest-probe-curl.sh.
 *
 * Run: npx wp-env run cli wp eval-file wp-content/plugins/blaze-mcp-toolkit-for-woocommerce/tests/Integration/test-input-schema.php
 *
 * @package Blaze\McpToolkit
 */

// phpcs:disable WordPress.Security, WordPress.NamingConventions.PrefixAllGlobals, WordPress.PHP.DevelopmentFunctions

require_once __DIR__ . '/assert.php';

use Blaze\McpToolkit\Bundled\Commerce;

const BLZMCP_IS_NO_INPUT = array(
	'blaze-mcp-toolkit/access-check',
	'blaze-mcp-toolkit/store-profile',
	'blaze-mcp-toolkit/readiness-score',
	'blaze-mcp-toolkit/recommendations',
);

/**
 * Paths where core's validator expects an array (or a boolean for additionalProperties) and the
 * schema has something else.
 *
 * @param mixed  $schema Schema or sub-schema.
 * @param string $path   Path so far.
 * @return array<int, string>
 */
function blzmcp_is_bad_paths( $schema, string $path = '$' ): array {
	if ( ! is_array( $schema ) ) {
		return array( $path );
	}
	$out = array();
	foreach ( array( 'properties', 'patternProperties' ) as $map ) {
		if ( ! array_key_exists( $map, $schema ) ) {
			continue;
		}
		if ( ! is_array( $schema[ $map ] ) ) {
			$out[] = "{$path}.{$map}";
			continue;
		}
		foreach ( $schema[ $map ] as $name => $child ) {
			$out = array_merge( $out, blzmcp_is_bad_paths( $child, "{$path}.{$map}.{$name}" ) );
		}
	}
	if ( array_key_exists( 'items', $schema ) ) {
		$out = array_merge( $out, blzmcp_is_bad_paths( $schema['items'], "{$path}.items" ) );
	}
	if ( array_key_exists( 'additionalProperties', $schema ) && ! is_bool( $schema['additionalProperties'] ) ) {
		$out = array_merge( $out, blzmcp_is_bad_paths( $schema['additionalProperties'], "{$path}.additionalProperties" ) );
	}
	foreach ( array( 'anyOf', 'oneOf', 'allOf' ) as $list ) {
		foreach ( (array) ( $schema[ $list ] ?? array() ) as $i => $child ) {
			$out = array_merge( $out, blzmcp_is_bad_paths( $child, "{$path}.{$list}.{$i}" ) );
		}
	}
	return $out;
}

/**
 * Dispatch a REST run request for an ability; never lets a PHP error escape.
 *
 * @param string     $name  Ability name.
 * @param mixed|null $input The `input` query parameter, or null for none.
 * @param bool       $post  POST with a JSON body instead of GET with query parameters.
 * @return array{status: int, code: string, error: string}
 */
function blzmcp_is_run( string $name, $input, bool $post = false ): array {
	try {
		$request = new WP_REST_Request( $post ? 'POST' : 'GET', '/wp-abilities/v1/abilities/' . $name . '/run' );
		if ( null !== $input ) {
			if ( $post ) {
				$request->set_header( 'Content-Type', 'application/json' );
				$request->set_body( (string) wp_json_encode( array( 'input' => $input ) ) );
			} else {
				$request->set_query_params( array( 'input' => $input ) );
			}
		}
		$response = rest_do_request( $request );
		$data     = $response->get_data();
		return array(
			'status' => $response->get_status(),
			'code'   => is_array( $data ) && isset( $data['code'] ) ? (string) $data['code'] : '',
			'error'  => '',
		);
	} catch ( \Throwable $e ) {
		return array(
			'status' => 0,
			'code'   => '',
			'error'  => get_class( $e ) . ': ' . $e->getMessage(),
		);
	}
}

$admins = get_users(
	array(
		'role'   => 'administrator',
		'number' => 1,
	)
);
$admin  = $admins[0] ?? null;
blzmcp_it_assert( $admin instanceof WP_User, 'an administrator exists' );

$ours = array();
foreach ( wp_get_abilities() as $ability ) {
	$name = $ability->get_name();
	if ( str_starts_with( $name, 'blaze-mcp-toolkit/' ) || str_starts_with( $name, 'wc-analytics/' ) ) {
		$ours[ $name ] = $ability;
	}
}
ksort( $ours );
blzmcp_it_assert( count( $ours ) >= 14, 'Blaze and bundled abilities are registered (' . count( $ours ) . ')' );
$standing_aside = class_exists( Commerce::class ) && Commerce::is_standing_aside();
$no_input       = $standing_aside ? array( 'blaze-mcp-toolkit/access-check' ) : BLZMCP_IS_NO_INPUT;
foreach ( $no_input as $name ) {
	blzmcp_it_assert( isset( $ours[ $name ] ), "{$name} is registered" );
}

// ---------------------------------------------------------------------------------------------
// The registered schemas.
foreach ( $ours as $name => $ability ) {
	$schema = $ability->get_input_schema();
	blzmcp_it_equals( array(), blzmcp_is_bad_paths( $schema ), "{$name}: no object where core's validator reads an array" );
}
foreach ( $no_input as $name ) {
	if ( ! isset( $ours[ $name ] ) ) {
		continue;
	}
	$schema = $ours[ $name ]->get_input_schema();
	blzmcp_it_equals( '{"type":"object","additionalProperties":false,"default":{}}', wp_json_encode( $schema ), "{$name}: published input schema (Abilities API) is the closed empty object" );

	// What an MCP client sees through MCP Adapter: the adapter adds an empty properties object.
	if ( class_exists( '\WP\MCP\Domain\Tools\RegisterAbilityAsMcpTool' ) ) {
		$built = \WP\MCP\Domain\Tools\RegisterAbilityAsMcpTool::build( $ours[ $name ] );
		$mcp   = is_array( $built ) ? (array) ( $built['tool_data']['inputSchema'] ?? array() ) : array();
		blzmcp_it_assert( 'object' === ( $mcp['type'] ?? null ) && false === ( $mcp['additionalProperties'] ?? null ), "{$name}: MCP Adapter tool schema is a closed object" );
		blzmcp_it_equals( '{}', wp_json_encode( $mcp['properties'] ?? null ), "{$name}: MCP Adapter still publishes properties: {}" );
	}
}

// ---------------------------------------------------------------------------------------------
// Direct calls as an administrator.
if ( $admin instanceof WP_User ) {
	wp_set_current_user( $admin->ID );
	foreach ( $no_input as $name ) {
		if ( ! isset( $ours[ $name ] ) ) {
			continue;
		}
		$ability = $ours[ $name ];
		foreach ( array(
			'no input'     => null,
			'empty array'  => array(),
			'empty object' => new stdClass(),
		) as $label => $input ) {
			try {
				$result = null === $input ? $ability->execute() : $ability->execute( $input );
				$err    = is_wp_error( $result ) ? $result->get_error_code() . ': ' . $result->get_error_message() : '';
			} catch ( \Throwable $e ) {
				$result = null;
				$err    = get_class( $e ) . ': ' . $e->getMessage();
			}
			blzmcp_it_assert( is_array( $result ), "{$name}: runs with {$label}" . ( '' === $err ? '' : " ({$err})" ) );
		}
		foreach ( array(
			'an unknown key'     => array( 'x' => 1 ),
			'a nested key'       => array( 'x' => array( 'y' => 1 ) ),
			'a list'             => array( 1, 2 ),
			'a string'           => 'x',
			'an unknown key obj' => (object) array( 'x' => 1 ),
		) as $label => $input ) {
			try {
				$result = $ability->execute( $input );
				$code   = is_wp_error( $result ) ? $result->get_error_code() : ( is_array( $result ) ? 'array' : gettype( $result ) );
			} catch ( \Throwable $e ) {
				$code = get_class( $e ) . ': ' . $e->getMessage();
			}
			blzmcp_it_equals( 'ability_invalid_input', $code, "{$name}: execute() rejects {$label}" );
		}
	}
}

// ---------------------------------------------------------------------------------------------
// REST run requests. Input preparation runs before the ability's permission check, so the anonymous
// requests reach the validator too.
foreach ( array( 0, $admin instanceof WP_User ? $admin->ID : 0 ) as $user_id ) {
	wp_set_current_user( $user_id );
	$who = 0 === $user_id ? 'anonymous' : 'administrator';
	foreach ( $no_input as $name ) {
		if ( ! isset( $ours[ $name ] ) ) {
			continue;
		}
		foreach ( array(
			'GET input[x]=1'       => array( array( 'x' => '1' ), false ),
			'GET input[x][y]=1'    => array( array( 'x' => array( 'y' => '1' ) ), false ),
			'GET input=abc'        => array( 'abc', false ),
			'POST {"input":{"x"}}' => array( array( 'x' => 1 ), true ),
		) as $label => $case ) {
			$r = blzmcp_is_run( $name, $case[0], $case[1] );
			// POST to a read-only ability may be refused for its method first; that is still not a 5xx.
			if ( $case[1] && 405 === $r['status'] ) {
				blzmcp_it_assert( '' === $r['error'], "{$who} {$name}: {$label} refused by method (405), no PHP error" );
				continue;
			}
			blzmcp_it_equals( array( 400, 'ability_invalid_input', '' ), array( $r['status'], $r['code'], $r['error'] ), "{$who} {$name}: {$label} is rejected as invalid input" );
		}
		$r = blzmcp_is_run( $name, null );
		if ( 0 === $user_id ) {
			blzmcp_it_assert( in_array( $r['status'], array( 401, 403 ), true ) && '' === $r['error'], "anonymous {$name}: no input is refused by permission (HTTP {$r['status']})" );
		} else {
			blzmcp_it_equals( array( 200, '' ), array( $r['status'], $r['error'] ), "administrator {$name}: runs over REST with no input" );
			$r = blzmcp_is_run( $name, array() );
			blzmcp_it_equals( array( 200, '' ), array( $r['status'], $r['error'] ), "administrator {$name}: runs over REST with an empty input" );
		}
	}

	// Every other Blaze and bundled ability: an unknown key never causes a PHP error or a 5xx, and a
	// closed schema rejects it.
	foreach ( $ours as $name => $ability ) {
		if ( in_array( $name, $no_input, true ) ) {
			continue;
		}
		$r      = blzmcp_is_run( $name, array( 'blzmcp_unknown_key' => '1' ) );
		$closed = false === ( $ability->get_input_schema()['additionalProperties'] ?? null );
		blzmcp_it_assert( '' === $r['error'] && $r['status'] >= 200 && $r['status'] < 500, "{$who} {$name}: an unknown key answers HTTP {$r['status']}, no PHP error" . ( '' === $r['error'] ? '' : " ({$r['error']})" ) );
		if ( $closed ) {
			blzmcp_it_equals( 400, $r['status'], "{$who} {$name}: closed schema rejects the unknown key" );
		}
	}
}
wp_set_current_user( 0 );
blzmcp_it_finish();
