export function CommandDeck() {
  const width = 12;
  const depth = 10;

  const corners: [number, number][] = [
    [-width * 0.5 + 0.22, -depth * 0.5 + 0.22],
    [width * 0.5 - 0.22, -depth * 0.5 + 0.22],
    [-width * 0.5 + 0.22, depth * 0.5 - 0.22],
    [width * 0.5 - 0.22, depth * 0.5 - 0.22],
  ];

  return (
    <group position={[0, -0.25, 0]}>
      {/* Large, clean square robotics lab floor slab */}
      <mesh receiveShadow position={[0, 0, 0]}>
        <boxGeometry args={[width, 0.46, depth]} />
        <meshStandardMaterial color="#12274c" metalness={0.45} roughness={0.45} />
      </mesh>

      {/* Recessed brushed dark-navy upper lab surface */}
      <mesh receiveShadow position={[0, 0.245, 0]}>
        <boxGeometry args={[width - 0.3, 0.04, depth - 0.3]} />
        <meshStandardMaterial color="#173363" metalness={0.35} roughness={0.52} />
      </mesh>

      {/* Subtle brushed grid lines */}
      <gridHelper args={[11.4, 24, '#244e94', '#163569']} position={[0, 0.27, 0]} />

      {/* Crisp cyan perimeter trim */}
      <mesh position={[0, 0.27, -depth * 0.5 + 0.14]}>
        <boxGeometry args={[width - 0.28, 0.02, 0.04]} />
        <meshBasicMaterial color="#38bdf8" transparent opacity={0.75} />
      </mesh>
      <mesh position={[0, 0.27, depth * 0.5 - 0.14]}>
        <boxGeometry args={[width - 0.28, 0.02, 0.04]} />
        <meshBasicMaterial color="#38bdf8" transparent opacity={0.75} />
      </mesh>
      <mesh position={[-width * 0.5 + 0.14, 0.27, 0]}>
        <boxGeometry args={[0.04, 0.02, depth - 0.28]} />
        <meshBasicMaterial color="#38bdf8" transparent opacity={0.75} />
      </mesh>
      <mesh position={[width * 0.5 - 0.14, 0.27, 0]}>
        <boxGeometry args={[0.04, 0.02, depth - 0.28]} />
        <meshBasicMaterial color="#38bdf8" transparent opacity={0.75} />
      </mesh>

      {/* Corner LED bollards */}
      {corners.map(([cx, cz], idx) => (
        <group key={idx} position={[cx, 0.38, cz]}>
          <mesh castShadow>
            <cylinderGeometry args={[0.08, 0.1, 0.24, 12]} />
            <meshStandardMaterial color="#0f172a" metalness={0.7} roughness={0.3} />
          </mesh>
          <mesh position={[0, 0.13, 0]}>
            <cylinderGeometry args={[0.06, 0.06, 0.04, 12]} />
            <meshStandardMaterial color="#38bdf8" emissive="#38bdf8" emissiveIntensity={1.2} />
          </mesh>
        </group>
      ))}
    </group>
  );
}
