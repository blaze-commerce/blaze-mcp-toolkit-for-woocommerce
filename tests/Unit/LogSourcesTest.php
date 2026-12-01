<?php
/**
 * @package Blaze\McpToolkit
 */

declare( strict_types=1 );

namespace Blaze\McpToolkit\Tests\Unit;

use Blaze\McpToolkit\Diagnostics\LogSources;
use PHPUnit\Framework\TestCase;

final class LogSourcesTest extends TestCase {

	/** @var string[] */
	private array $cleanup = array();

	private string $old_error_log = '';

	protected function setUp(): void {
		$this->old_error_log = (string) ini_get( 'error_log' );
	}

	protected function tearDown(): void {
		ini_set( 'error_log', $this->old_error_log ); // phpcs:ignore WordPress.PHP.IniSet.Risky
		foreach ( $this->cleanup as $path ) {
			if ( is_dir( $path ) ) {
				foreach ( (array) glob( $path . '/*' ) as $f ) {
					unlink( $f ); // phpcs:ignore WordPress.WP.AlternativeFunctions.unlink_unlink
				}
				rmdir( $path ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_rmdir
			} elseif ( file_exists( $path ) ) {
				unlink( $path ); // phpcs:ignore WordPress.WP.AlternativeFunctions.unlink_unlink
			}
		}
	}

	private function tmp_file( string $content ): string {
		$f = tempnam( sys_get_temp_dir(), 'blzmcp' );
		file_put_contents( $f, $content ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		$this->cleanup[] = $f;
		return $f;
	}

	private function tmp_dir(): string {
		$d = sys_get_temp_dir() . '/blzmcp_' . uniqid();
		mkdir( $d ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_mkdir
		$this->cleanup[] = $d;
		return $d;
	}

	private function by_id( array $sources, string $id ): array {
		foreach ( $sources as $s ) {
			if ( $s['id'] === $id ) {
				return $s;
			}
		}
		$this->fail( "Source $id missing" );
	}

	public function test_tail_reads_only_last_bytes(): void {
		$f = tempnam( sys_get_temp_dir(), 'blzmcp' );
		$this->cleanup[] = $f;
		$h = fopen( $f, 'w' ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_fopen
		$line = str_repeat( 'x', 99 ) . "\n";
		for ( $i = 0; $i < 62000; $i++ ) { // About 6.2 MB.
			fwrite( $h, $line ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_fwrite
		}
		fwrite( $h, "LAST\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_fwrite
		fclose( $h ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_fclose
		$this->assertGreaterThan( 6000000, filesize( $f ) );

		$lines = LogSources::tail( $f, 1024, array( realpath( $f ) ) );
		$this->assertNotEmpty( $lines );
		$this->assertSame( 'LAST', end( $lines ) );
		$this->assertLessThanOrEqual( 1024, strlen( implode( "\n", $lines ) ) );
		$this->assertSame( str_repeat( 'x', 99 ), $lines[0], 'First element is a whole line.' );
	}

	public function test_tail_small_file_keeps_first_line(): void {
		$f = $this->tmp_file( "one\r\ntwo\nthree" );
		$this->assertSame( array( 'one', 'two', 'three' ), LogSources::tail( $f, 5242880, array( realpath( $f ) ) ) );
	}

	public function test_tail_never_reads_more_than_5mb(): void {
		$f = $this->tmp_file( str_repeat( "abcdefghi\n", 700000 ) ); // 7 MB.
		$lines = LogSources::tail( $f, 999999999, array( realpath( $f ) ) );
		$this->assertLessThanOrEqual( 5242880, strlen( implode( "\n", $lines ) ) );
	}

	public function test_tail_failures_return_empty(): void {
		$this->assertSame( array(), LogSources::tail( '/nonexistent/blzmcp.log' ) );
		$this->assertSame( array(), LogSources::tail( sys_get_temp_dir() ) );
		$this->assertSame( array(), LogSources::tail( '' ) );
		$this->assertSame( array(), LogSources::tail( $this->tmp_file( 'x' ), 0, null ) );
	}

	public function test_unreadable_source_is_reported_not_thrown(): void {
		ini_set( 'error_log', '/dev/stderr' ); // phpcs:ignore WordPress.PHP.IniSet.Risky
		$s = $this->by_id( LogSources::sources(), 'php_error_log' );
		$this->assertFalse( $s['readable'] );
		$this->assertNotNull( $s['reason'] );
	}

	/**
	 * Managed hosts such as Kinsta leave error_log empty with log_errors on, so PHP-FPM sends
	 * errors to the web server's own log, which open_basedir keeps out of PHP's reach. The source
	 * stays unreadable (amber), but the reason must not read as "logging is off".
	 */
	public function test_empty_error_log_with_log_errors_on_says_server_log(): void {
		$dir = $this->tmp_dir();

		foreach ( array( 'fpm-fcgi', 'cgi-fcgi', 'apache2handler', 'litespeed' ) as $sapi ) {
			$s = $this->by_id( LogSources::resolve( null, '', null, $dir, true, false, $sapi ), 'php_error_log' );
			$this->assertFalse( $s['readable'], $sapi );
			$this->assertNull( $s['path'], $sapi );
			$this->assertStringStartsWith( LogSources::SERVER_LOG_REASON, (string) $s['reason'], $sapi );
			$this->assertStringNotContainsString( 'Kinsta', (string) $s['reason'], $sapi );
			$this->assertStringNotContainsString( 'recorded', (string) $s['reason'], $sapi );
		}

		$kinsta = $this->by_id( LogSources::resolve( null, '', null, $dir, true, true, 'fpm-fcgi' ), 'php_error_log' );
		$this->assertFalse( $kinsta['readable'] );
		$this->assertStringStartsWith( LogSources::SERVER_LOG_REASON, (string) $kinsta['reason'] );
		$this->assertStringContainsString( 'If this site is on Kinsta', (string) $kinsta['reason'] );
	}

	public function test_server_log_reason_only_when_it_is_true(): void {
		$dir = $this->tmp_dir();
		// CLI (wp-cli, STDIO transport): an empty error_log means the terminal, not a server log.
		$cli = $this->by_id( LogSources::resolve( null, '', null, $dir, true, true, 'cli' ), 'php_error_log' );
		$this->assertSame( 'No log path is configured', $cli['reason'] );
		// Defaults (old four-argument callers) keep the old reason.
		$old = $this->by_id( LogSources::resolve( null, '', null, $dir ), 'php_error_log' );
		$this->assertSame( 'No log path is configured', $old['reason'] );
		// Logging off.
		$off = $this->by_id( LogSources::resolve( null, '', null, $dir, false, true, 'fpm-fcgi' ), 'php_error_log' );
		$this->assertSame( 'No log path is configured', $off['reason'] );
		// Whitespace-only error_log is a relative file name to PHP, not the server log.
		$ws = $this->by_id( LogSources::resolve( null, '   ', null, $dir, true, true, 'fpm-fcgi' ), 'php_error_log' );
		$this->assertStringStartsNotWith( LogSources::SERVER_LOG_REASON, (string) $ws['reason'] );
		// A configured path keeps the existing checks.
		$missing = $this->by_id( LogSources::resolve( null, '/nonexistent/y.log', null, $dir, true, true, 'fpm-fcgi' ), 'php_error_log' );
		$this->assertSame( 'Log file does not exist', $missing['reason'] );
		$set = $this->by_id( LogSources::resolve( null, $this->tmp_file( "x\n" ), null, $dir, true, true, 'fpm-fcgi' ), 'php_error_log' );
		$this->assertTrue( $set['readable'] );
	}

	public function test_ini_on_matches_php(): void {
		foreach ( array( '1', 'On', 'on', 'yes', 'true', '2', ' 1 ' ) as $v ) {
			$this->assertTrue( LogSources::ini_on( $v ), var_export( $v, true ) ); // phpcs:ignore WordPress.PHP.DevelopmentFunctions.error_log_var_export
		}
		foreach ( array( '', '0', 'Off', 'off', 'no', 'false', false, null ) as $v ) {
			$this->assertFalse( LogSources::ini_on( $v ), var_export( $v, true ) ); // phpcs:ignore WordPress.PHP.DevelopmentFunctions.error_log_var_export
		}
	}

	public function test_sources_under_cli_keeps_old_reason(): void {
		$old_log_errors = (string) ini_get( 'log_errors' );
		ini_set( 'error_log', '' ); // phpcs:ignore WordPress.PHP.IniSet.Risky
		ini_set( 'log_errors', '1' ); // phpcs:ignore WordPress.PHP.IniSet.log_errors_Disallowed
		try {
			$s = $this->by_id( LogSources::sources(), 'php_error_log' );
			$this->assertFalse( $s['readable'] );
			$this->assertSame( 'No log path is configured', $s['reason'] );
		} finally {
			ini_set( 'log_errors', $old_log_errors ); // phpcs:ignore WordPress.PHP.IniSet.log_errors_Disallowed
		}
	}

	public function test_resolve_handles_all_inputs_without_throwing(): void {
		$good = $this->tmp_file( "x\n" );
		$dir  = $this->tmp_dir();
		$cases = array(
			'bool true uses content dir' => array( true, '', $dir, false ),
			'false'                      => array( false, '', null, false ),
			'null'                       => array( null, '', null, false ),
			'empty string'               => array( '', '', null, false ),
			'syslog'                     => array( 'syslog', 'syslog', null, false ),
			'php stream'                 => array( 'php://stderr', 'php://stdout', null, false ),
			'dev stdout'                 => array( '/dev/stdout', '/dev/null', null, false ),
			'missing'                    => array( '/nonexistent/x.log', '/nonexistent/y.log', null, false ),
			'directory'                  => array( sys_get_temp_dir(), sys_get_temp_dir(), null, false ),
		);
		foreach ( $cases as $name => $c ) {
			$out = LogSources::resolve( $c[0], $c[1], $c[2], $dir );
			$this->assertCount( 3, $out, $name );
			foreach ( $out as $s ) {
				if ( 'wc_fatal' === $s['id'] && null === $c[2] ) {
					continue;
				}
				$this->assertFalse( $s['readable'], $name . ' ' . $s['id'] );
				$this->assertNotNull( $s['reason'], $name );
			}
		}
		$out = LogSources::resolve( $good, '', null, $dir );
		$this->assertTrue( $this->by_id( $out, 'wp_debug' )['readable'] );
		$this->assertSame( realpath( $good ), $this->by_id( $out, 'wp_debug' )['path'] );
		$this->assertNull( $this->by_id( $out, 'wp_debug' )['reason'] );
	}

	public function test_wp_debug_log_true_uses_content_dir_debug_log(): void {
		$dir = $this->tmp_dir();
		file_put_contents( $dir . '/debug.log', "x\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		$s = $this->by_id( LogSources::resolve( true, '', null, $dir ), 'wp_debug' );
		$this->assertTrue( $s['readable'] );
		$this->assertSame( realpath( $dir . '/debug.log' ), $s['path'] );
		$this->cleanup[] = $dir . '/debug.log';
	}

	public function test_wc_fatal_picks_newest_and_missing_dir_is_unreadable(): void {
		$dir = $this->tmp_dir();
		file_put_contents( $dir . '/fatal-errors-2026-10-01-aaa.log', "old\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		file_put_contents( $dir . '/fatal-errors-2026-10-20-bbb.log', "new\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		touch( $dir . '/fatal-errors-2026-10-01-aaa.log', time() - 1000 );
		touch( $dir . '/fatal-errors-2026-10-20-bbb.log', time() );
		$wc = $this->by_id( LogSources::resolve( false, '', $dir, $dir ), 'wc_fatal' );
		$this->assertTrue( $wc['readable'] );
		$this->assertSame( realpath( $dir . '/fatal-errors-2026-10-20-bbb.log' ), $wc['path'] );

		$none = $this->by_id( LogSources::resolve( false, '', null, $dir ), 'wc_fatal' );
		$this->assertFalse( $none['readable'] );
		$this->assertNotNull( $none['reason'] );
		$empty = $this->by_id( LogSources::resolve( false, '', $this->tmp_dir(), $dir ), 'wc_fatal' );
		$this->assertFalse( $empty['readable'] );
	}

	public function test_wc_fatal_files_within_window_newest_first(): void {
		$dir   = $this->tmp_dir();
		$older = $dir . '/fatal-errors-2026-10-18-aaa.log';
		$newer = $dir . '/fatal-errors-2026-10-21-bbb.log';
		$stale = $dir . '/fatal-errors-2026-09-01-ccc.log';
		file_put_contents( $older, "2026-10-18T10:00:00+00:00 CRITICAL older fatal\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		file_put_contents( $newer, "2026-10-21T10:00:00+00:00 CRITICAL newer fatal\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		file_put_contents( $stale, "2026-09-01T10:00:00+00:00 CRITICAL stale fatal\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		file_put_contents( $dir . '/other-2026-10-21.log', "not a fatal log\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		touch( $older, time() - 3 * 86400 );
		touch( $newer, time() - 60 );
		touch( $stale, time() - 40 * 86400 );

		$since = time() - 7 * 86400;
		$this->assertSame( array( realpath( $newer ), realpath( $older ) ), LogSources::wc_fatal_files( $since, $dir ) );
		$this->assertSame( array( realpath( $newer ) ), LogSources::wc_fatal_files( time() - 86400, $dir ) );

		// Lines come back oldest file first, and never include files outside the window.
		$lines = LogSources::wc_fatal_lines( $since, $dir );
		$this->assertSame(
			array( '2026-10-18T10:00:00+00:00 CRITICAL older fatal', '2026-10-21T10:00:00+00:00 CRITICAL newer fatal' ),
			$lines
		);
		$this->assertSame( array(), LogSources::wc_fatal_files( $since, null ) );
		$this->assertSame( array(), LogSources::wc_fatal_lines( $since, $dir . '/missing' ) );
	}

	public function test_wc_fatal_files_capped_at_seven_and_budget_split(): void {
		$dir = $this->tmp_dir();
		for ( $i = 1; $i <= 9; $i++ ) {
			$f = sprintf( '%s/fatal-errors-2026-10-%02d-x.log', $dir, $i );
			file_put_contents( $f, str_repeat( "2026-10-21T10:00:00+00:00 CRITICAL line {$i}\n", 3 ) ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
			touch( $f, time() - ( 10 - $i ) * 60 );
		}
		$files = LogSources::wc_fatal_files( time() - 86400, $dir );
		$this->assertCount( 7, $files );
		$this->assertSame( realpath( $dir . '/fatal-errors-2026-10-09-x.log' ), $files[0] );

		// 7 files share the budget: 7 * 50 bytes = 350 total, so each file gets 50 bytes (about one line).
		$lines = LogSources::wc_fatal_lines( time() - 86400, $dir, 350 );
		$this->assertLessThanOrEqual( 7, count( $lines ) );
		$this->assertGreaterThanOrEqual( 1, count( $lines ) );
	}

	public function test_wc_fatal_files_reject_symlink_escape(): void {
		$dir    = $this->tmp_dir();
		$target = $this->tmp_file( "2026-10-21T10:00:00+00:00 CRITICAL secret\n" );
		symlink( $target, $dir . '/fatal-errors-2026-10-21-x.log' );
		$this->cleanup[] = $dir . '/fatal-errors-2026-10-21-x.log';
		$this->assertSame( array(), LogSources::wc_fatal_files( time() - 86400, $dir ) );
		$this->assertSame( array(), LogSources::wc_fatal_lines( time() - 86400, $dir ) );
	}

	public function test_symlink_escaping_log_dir_is_rejected(): void {
		$dir = $this->tmp_dir();
		$target = $this->tmp_file( "secret\n" );
		symlink( $target, $dir . '/fatal-errors-2026-10-21-x.log' );
		$this->cleanup[] = $dir . '/fatal-errors-2026-10-21-x.log';
		$wc = $this->by_id( LogSources::resolve( false, '', $dir, $dir ), 'wc_fatal' );
		$this->assertFalse( $wc['readable'] );
		$this->assertNull( $wc['path'] );
		$this->assertNotNull( $wc['reason'] );
	}

	public function test_tail_refuses_paths_not_in_sources(): void {
		$f = $this->tmp_file( "a\nb\n" );
		$this->assertSame( array(), LogSources::tail( $f ) );
		$this->assertSame( array(), LogSources::tail( $f, 100, array( '/somewhere/else' ) ) );
	}

	public function test_vanished_file_tail_is_quiet(): void {
		$f    = $this->tmp_file( "a\nb\n" );
		$real = realpath( $f );
		unlink( $f ); // phpcs:ignore WordPress.WP.AlternativeFunctions.unlink_unlink
		$this->assertSame( array(), LogSources::tail( $f, 100, array( $real ) ) );
	}

	public function test_open_basedir_failure_is_quiet(): void {
		// open_basedir can only be tightened inside a process, so run a child PHP.
		$root   = dirname( __DIR__, 2 );
		$file   = $this->tmp_file( 'x' );
		$script = $this->tmp_file(
			'<?php define( "ABSPATH", "/x/" ); require ' . var_export( $root . '/vendor/autoload.php', true ) . ';' // phpcs:ignore WordPress.PHP.DevelopmentFunctions.error_log_var_export
			. '$w = 0; set_error_handler( function () use ( &$w ) { ++$w; return true; } );'
			. '$f = ' . var_export( $file, true ) . ';' // phpcs:ignore WordPress.PHP.DevelopmentFunctions.error_log_var_export
			. '$o = Blaze\\McpToolkit\\Diagnostics\\LogSources::resolve( $f, $f, $f, $f );'
			. '$t = Blaze\\McpToolkit\\Diagnostics\\LogSources::tail( $f, 100, array( $f ) );'
			. 'echo json_encode( array( $w, count( $o ), array_column( $o, "readable" ), $t ) );'
		);
		$cmd = escapeshellarg( PHP_BINARY ) . ' -d display_errors=0 -d open_basedir=' . escapeshellarg( $root ) . ' ' . escapeshellarg( $script ) . ' 2>&1';
		$out = shell_exec( $cmd ); // phpcs:ignore WordPress.PHP.DiscouragedPHPFunctions.system_calls_shell_exec
		$this->assertSame( array( 0, 3, array( false, false, false ), array() ), json_decode( (string) $out, true ), (string) $out );
	}

	public function test_truthy_wp_debug_log_values_mean_debug_log(): void {
		$dir = $this->tmp_dir();
		file_put_contents( $dir . '/debug.log', "x\n" ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		$this->cleanup[] = $dir . '/debug.log';
		foreach ( array( true, 1, '1', 'true', 'TRUE' ) as $v ) {
			$s = $this->by_id( LogSources::resolve( $v, '', null, $dir ), 'wp_debug' );
			$this->assertTrue( $s['readable'], var_export( $v, true ) ); // phpcs:ignore WordPress.PHP.DevelopmentFunctions.error_log_var_export
		}
	}

	// ---------------------------------------------------------------- payment-health structured reader.

	private function wc_file( string $dir, string $name, string $content ): string {
		$path = $dir . '/' . $name;
		file_put_contents( $path, $content ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_system_operations_file_put_contents
		return $path;
	}

	public function test_source_files_match_exact_source_and_rotation(): void {
		$dir = $this->tmp_dir();
		$this->wc_file( $dir, 'woocommerce-gateway-stripe-2026-11-14-abc123.log', "x\n" );
		$this->wc_file( $dir, 'woocommerce-gateway-stripe.1-2026-11-13-abc123.log', "x\n" );
		$this->wc_file( $dir, 'woocommerce-gateway-stripe-extra-2026-11-14-abc123.log', "x\n" );
		$this->wc_file( $dir, 'my-woocommerce-gateway-stripe-2026-11-14-abc123.log', "x\n" );
		$this->wc_file( $dir, 'woocommerce-gateway-stripe.log', "x\n" );
		$r = LogSources::source_files( array( 'woocommerce-gateway-stripe' ), 0, $dir );
		$this->assertTrue( $r['ok'] );
		$this->assertCount( 2, $r['files'], 'exact source and its rotation only' );
		$this->assertFalse( $r['truncated'] );
		foreach ( $r['files'] as $f ) {
			$this->assertSame( 'woocommerce-gateway-stripe', $f['source'] );
		}
	}

	public function test_source_files_reports_missing_directory_and_no_source(): void {
		$missing = LogSources::source_files( array( 'woocommerce-gateway-stripe' ), 0, sys_get_temp_dir() . '/blzmcp_missing_' . uniqid() );
		$this->assertFalse( $missing['ok'] );
		$this->assertSame( 'log_directory_unavailable', $missing['reason'] );
		$this->assertFalse( LogSources::source_files( array( 'x1' ), 0, 'php://memory' )['ok'], 'streams are never a log directory' );

		$empty = LogSources::source_files( array( 'woocommerce-gateway-stripe' ), 0, $this->tmp_dir() );
		$this->assertTrue( $empty['ok'] );
		$this->assertSame( array(), $empty['files'], 'readable directory, no matching source' );
	}

	public function test_source_files_cap_and_since(): void {
		$dir = $this->tmp_dir();
		for ( $i = 1; $i <= 9; $i++ ) {
			$p = $this->wc_file( $dir, sprintf( 'woocommerce-gateway-stripe-2026-11-%02d-abc.log', $i ), "x\n" );
			touch( $p, 1794000000 + $i * 86400 );
		}
		$r = LogSources::source_files( array( 'woocommerce-gateway-stripe' ), 0, $dir );
		$this->assertCount( LogSources::MAX_WC_FILES, $r['files'] );
		$this->assertTrue( $r['truncated'], 'cap is reported, not silent' );
		$this->assertStringContainsString( '2026-11-09', $r['files'][0]['path'], 'newest first' );
		$recent = LogSources::source_files( array( 'woocommerce-gateway-stripe' ), 1794000000 + 8 * 86400, $dir );
		$this->assertCount( 2, $recent['files'] );
		$this->assertFalse( $recent['truncated'] );
	}

	public function test_source_files_rejects_escaping_symlink(): void {
		$dir     = $this->tmp_dir();
		$outside = $this->tmp_file( "2026-11-14T20:05:00+00:00 ERROR secret\n" );
		symlink( $outside, $dir . '/woocommerce-gateway-stripe-2026-11-14-abc.log' );
		$this->cleanup[] = $dir . '/woocommerce-gateway-stripe-2026-11-14-abc.log';
		$r               = LogSources::source_files( array( 'woocommerce-gateway-stripe' ), 0, $dir );
		$this->assertSame( array(), $r['files'] );
		$this->assertTrue( $r['truncated'], 'a skipped candidate makes the listing incomplete' );
		$this->assertSame( 'file_unreadable', $r['reason'] );
	}

	public function test_read_bounded_flags_partial_and_failures(): void {
		$f    = $this->tmp_file( "first line cut\nsecond\nthird\n" );
		$real = realpath( $f );
		$full = LogSources::read_bounded( $f, 1000, array( $real ) );
		$this->assertTrue( $full['ok'] );
		$this->assertFalse( $full['partial'] );
		$this->assertSame( array( 'first line cut', 'second', 'third' ), $full['lines'] );

		$cut = LogSources::read_bounded( $f, 10, array( $real ) );
		$this->assertTrue( $cut['partial'] );
		$this->assertSame( array( 'third' ), $cut['lines'], 'partial first line dropped' );

		$this->assertFalse( LogSources::read_bounded( $f, 1000, array() )['ok'], 'not on the allow list' );
		$this->assertFalse( LogSources::read_bounded( '/dev/null', 1000, array( '/dev/null' ) )['ok'], 'device' );
		$this->assertFalse( LogSources::read_bounded( $f . '/../' . basename( $f ) . 'x', 1000, array( $real ) )['ok'], 'traversal to a missing file' );

		$empty = LogSources::read_bounded( $this->tmp_file( '' ), 1000, array( realpath( end( $this->cleanup ) ) ) );
		$this->assertTrue( $empty['ok'], 'empty readable file is a successful read' );
		$this->assertSame( array(), $empty['lines'] );

		unlink( $f ); // phpcs:ignore WordPress.WP.AlternativeFunctions.unlink_unlink
		$this->assertFalse( LogSources::read_bounded( $f, 1000, array( $real ) )['ok'], 'file disappearing after discovery' );
	}
}
