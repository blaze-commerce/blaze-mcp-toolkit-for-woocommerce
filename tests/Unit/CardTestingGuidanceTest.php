<?php
/**
 * Answer guidance for the card-testing check and the workflows that run it.
 *
 * The API smoke found two answer errors the plugin's own guidance invited (recorded networks
 * described as IP addresses; a weekly review silent about payment methods that could not be judged
 * on their own) and several the guidance already forbade. These tests pin the guidance that now
 * covers them, and that its definition of a recorded network matches how the order reader groups
 * saved addresses. The texts are read from the source files: no WordPress is loaded.
 *
 * @package Blaze\McpToolkit
 */

declare( strict_types=1 );

namespace Blaze\McpToolkit\Tests\Unit;

use PHPUnit\Framework\TestCase;

final class CardTestingGuidanceTest extends TestCase {

	private static function source( string $path ): string {
		return str_replace( "\r\n", "\n", (string) file_get_contents( dirname( __DIR__, 2 ) . '/' . $path ) ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_get_contents_file_get_contents -- local repository file.
	}

	public function test_a_recorded_network_is_defined_as_the_address_block_the_reader_uses(): void {
		$orders = self::source( 'src/Diagnostics/CardTestingOrders.php' );
		$this->assertStringContainsString( 'reduced to its /24 (IPv4) or /64 (IPv6) network', $orders, 'the reader groups saved addresses by /24 and /64' );
		foreach ( array( 'src/Abilities/CardTesting.php', 'src/Diagnostics/CardTestingRules.php', 'src/Workflows/AbstractWorkflow.php' ) as $file ) {
			$this->assertStringContainsString( 'IPv4 /24 or IPv6 /64', self::source( $file ), "{$file} says what a recorded network is, as the reader groups it" );
		}
		$this->assertStringContainsString( 'never one IP address, so call them networks, not IP addresses', self::source( 'src/Abilities/CardTesting.php' ) );
		$this->assertStringContainsString( 'never one IP address: say networks, not IP addresses', self::source( 'src/Workflows/AbstractWorkflow.php' ) );
		$this->assertStringContainsString( 'the 3 largest recorded networks (address blocks, not single addresses) held', self::source( 'src/Diagnostics/CardTestingRules.php' ), 'the likely-burst summary says it too' );
	}

	public function test_the_check_keeps_its_own_verdict_and_recency_wording(): void {
		$description = self::source( 'src/Abilities/CardTesting.php' );
		$this->assertStringContainsString( 'Describe likely_attack in its own words, "consistent with likely card testing"', $description );
		$this->assertStringContainsString( 'never that an attack is happening now or has not stopped', $description );
		$this->assertStringContainsString( 'use the returned times rather than working out your own intervals', $description );
		$this->assertStringContainsString( 'never say an attack is happening now or has not stopped', self::source( 'src/Workflows/AbstractWorkflow.php' ) );
	}

	public function test_no_conclusion_is_drawn_from_the_example_orders(): void {
		$this->assertStringContainsString( "never draw the burst\\'s timing, spacing, amounts or any rate-limit conclusion from them", self::source( 'src/Abilities/CardTesting.php' ) );
		$this->assertStringContainsString( "never draw the burst\\'s timing, spacing or amounts from them", self::source( 'src/Workflows/AbstractWorkflow.php' ) );
	}

	public function test_the_weekly_review_states_the_payment_methods_it_could_not_judge(): void {
		$weekly = self::source( 'src/Workflows/WeeklyStoreReview.php' );
		$this->assertStringContainsString( 'payment methods are unknown because their own earlier history is too thin to judge them alone (reason baseline_insufficient_volume)', $weekly );
		$this->assertStringContainsString( 'say so in the Watch List: those payment methods could not be judged on their own, so do not name one as the method under attack', $weekly );
		$this->assertStringContainsString( 'A method marked method_manual (bank transfer, cheque, cash on delivery) is not part of that gap.', $weekly, 'a manual method is never reported as a thin-history gap' );
	}

	public function test_the_changelog_names_the_guidance_change(): void {
		$this->assertStringContainsString( 'a recorded network is an address block, not one IP address', self::source( 'readme.txt' ) );
	}

	public function test_the_whole_readme_has_no_em_or_en_dash_and_still_names_the_easy_mcp_rows(): void {
		$readme = self::source( 'readme.txt' );
		$this->assertStringNotContainsString( "\u{2014}", $readme, 'no em dash anywhere in the published readme' );
		$this->assertStringNotContainsString( "\u{2013}", $readme, 'no en dash anywhere in the published readme' );
		$this->assertSame( 2, substr_count( $readme, 'under Customize permissions tick the two Abilities rows for **Blaze-mcp-toolkit** and **Wc-analytics**' ), 'install step and FAQ still name both Easy MCP AI consent rows' );
	}
}
