<?php
/**
 * Input schemas as core's REST schema validator reads them.
 *
 * Core's validator and sanitiser index `properties`, `patternProperties` and `items` as PHP arrays,
 * so an object in any of those places is a fatal error as soon as an input reaches it, and that
 * happens before an ability's permission check. The no-input abilities must also keep accepting a
 * call with no arguments.
 *
 * @package Blaze\McpToolkit
 */

declare( strict_types=1 );

namespace Blaze\McpToolkit\Tests\Unit;

use Blaze\McpToolkit\Abilities\AccessCheck;
use Blaze\McpToolkit\Abilities\Registrar;
use Blaze\McpToolkit\Abilities\Store\ReadinessScore;
use Blaze\McpToolkit\Abilities\Store\Recommendations;
use Blaze\McpToolkit\Abilities\Store\StoreProfile;
use Blaze\McpToolkit\Bundled\Commerce;
use PHPUnit\Framework\TestCase;

final class InputSchemaTest extends TestCase {

	/**
	 * The abilities that take no input.
	 *
	 * @return array<string, array{0: class-string}>
	 */
	public static function no_input_abilities(): array {
		return array(
			'access-check'    => array( AccessCheck::class ),
			'store-profile'   => array( StoreProfile::class ),
			'readiness-score' => array( ReadinessScore::class ),
			'recommendations' => array( Recommendations::class ),
		);
	}

	/**
	 * Every ability class the plugin registers (ours, the workflows and the bundled store tools).
	 *
	 * @return array<string, array{0: class-string}>
	 */
	public static function all_abilities(): array {
		$out = array();
		foreach ( array_merge( Registrar::ABILITIES, Commerce::STORE_ABILITIES ) as $class ) {
			$out[ $class ] = array( $class );
		}
		return $out;
	}

	/**
	 * The class's input schema, as passed to wp_register_ability().
	 *
	 * @param class-string $class_name Ability class.
	 * @return array<string, mixed>
	 */
	private static function input_schema( string $class_name ): array {
		return ( new \ReflectionMethod( $class_name, 'input_schema' ) )->invoke( null );
	}

	/**
	 * Paths in a schema where core expects an array (or, for additionalProperties, a boolean) and
	 * finds something else.
	 *
	 * @param mixed  $schema Schema or sub-schema.
	 * @param string $path   Path so far.
	 * @return array<int, string>
	 */
	private static function bad_paths( $schema, string $path = '$' ): array {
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
				$out = array_merge( $out, self::bad_paths( $child, "{$path}.{$map}.{$name}" ) );
			}
		}
		if ( array_key_exists( 'items', $schema ) ) {
			$out = array_merge( $out, self::bad_paths( $schema['items'], "{$path}.items" ) );
		}
		if ( array_key_exists( 'additionalProperties', $schema ) && ! is_bool( $schema['additionalProperties'] ) ) {
			$out = array_merge( $out, self::bad_paths( $schema['additionalProperties'], "{$path}.additionalProperties" ) );
		}
		foreach ( array( 'anyOf', 'oneOf', 'allOf' ) as $list ) {
			foreach ( (array) ( $schema[ $list ] ?? array() ) as $i => $child ) {
				$out = array_merge( $out, self::bad_paths( $child, "{$path}.{$list}.{$i}" ) );
			}
		}
		return $out;
	}

	/**
	 * @dataProvider no_input_abilities
	 *
	 * @param class-string $class_name Ability class.
	 */
	public function test_no_input_schema_rejects_keys_without_a_properties_object( string $class_name ): void {
		$schema = self::input_schema( $class_name );
		$this->assertSame( 'object', $schema['type'] ?? null );
		$this->assertFalse( $schema['additionalProperties'] ?? null, 'unknown keys are rejected' );
		$this->assertArrayNotHasKey( 'properties', $schema, 'no properties key for core to index' );
		$this->assertEquals( new \stdClass(), $schema['default'] ?? null, 'an empty default keeps no-argument calls valid' );
		$this->assertSame( '{"type":"object","additionalProperties":false,"default":{}}', json_encode( $schema ) );
	}

	/**
	 * @dataProvider all_abilities
	 *
	 * @param class-string $class_name Ability class.
	 */
	public function test_no_object_where_core_reads_an_array( string $class_name ): void {
		$schema = self::input_schema( $class_name );
		$this->assertSame( array(), self::bad_paths( $schema ), "{$class_name} input schema" );
	}

	public function test_the_walker_finds_an_object_properties_map(): void {
		$this->assertSame( array( '$.properties' ), self::bad_paths( array( 'type' => 'object', 'properties' => new \stdClass() ) ) );
		$this->assertSame( array( '$.properties.a.items' ), self::bad_paths( array( 'properties' => array( 'a' => array( 'items' => new \stdClass() ) ) ) ) );
		$this->assertSame( array(), self::bad_paths( array( 'type' => 'object', 'additionalProperties' => false ) ) );
	}
}
