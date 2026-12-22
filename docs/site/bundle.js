// Load the static snapshots and their viewers in dependency order.
for (const file of [
  'task-names.js?v=a481b40a3b09',
  'candidates.js?v=993e97c44108',
  'current-analog-evaluation.js?v=892bf920caba',
  'package-index.js?v=00f8d548b34c',
  'compare-previews.js?v=1117877f5f53',
  'rnl-viewer.js?v=d51e6341ff1f',
  'probe-viewer.js?v=a3696683bcfc',
  'package-viewer.js?v=98710028229c',
  'candidate-viewer.js?v=6ddc3dbace69',
  'motion.js?v=21cc95c47527',
  'stage2-per-layout.js?v=beyonddrc-v85',
  'app.js?v=193db894d3bc',
]) {
  const script = document.createElement('script');
  script.async = false;
  script.src = 'docs/site/' + file;
  document.head.append(script);
}
