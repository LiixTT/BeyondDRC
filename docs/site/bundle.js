// Load the static snapshots and their viewers in dependency order.
for (const file of [
  'data.js?v=b8103a2be9ae',
  'task-names.js?v=0b2aeb215e0f',
  'candidates.js?v=993e97c44108',
  'current-analog-evaluation.js?v=892bf920caba',
  'package-index.js?v=5f694c8de7c4',
  'compare-previews.js?v=3e0530074b32',
  'rnl-viewer.js?v=355fd9e48a6f',
  'probe-viewer.js?v=b2600824822b',
  'package-viewer.js?v=98710028229c',
  'candidate-viewer.js?v=6ddc3dbace69',
  'motion.js?v=21cc95c47527',
  'stage2-per-layout.js?v=beyonddrc-v85',
  'app.js?v=beyonddrc-v86',
]) {
  const script = document.createElement('script');
  script.async = false;
  script.src = 'docs/site/' + file;
  document.head.append(script);
}
