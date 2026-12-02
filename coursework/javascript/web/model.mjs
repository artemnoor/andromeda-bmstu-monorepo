import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';

export async function showCampus(container) {
  const campus = await new GLTFLoader().loadAsync('/campus.glb');
  const scene = new THREE.Scene();
  scene.background = new THREE.Color('#202020');
  scene.add(campus.scene);
  scene.add(new THREE.HemisphereLight('#ffffff', '#393049', 2));
  const sun = new THREE.DirectionalLight('#ffffff', 2);
  sun.position.set(4, 8, 5);
  scene.add(sun);
  const camera = new THREE.PerspectiveCamera(40, 1, 0.1, 100);
  camera.position.set(5, 4, 7);
  camera.lookAt(0, 0.35, 0);
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  container.append(renderer.domElement);
  const resize = () => {
    camera.aspect = container.clientWidth / container.clientHeight;
    camera.updateProjectionMatrix();
    renderer.setSize(container.clientWidth, container.clientHeight);
    renderer.render(scene, camera);
  };
  new ResizeObserver(resize).observe(container);
  container.addEventListener('pointermove', (event) => {
    if (!event.buttons) return;
    campus.scene.rotation.y += event.movementX * 0.015;
    renderer.render(scene, camera);
  });
  resize();
}
