// Load the static snapshots and their viewers in dependency order.
for (const file of [
  'task-names.js?v=a9faeb7b1a53',
  'candidates.js?v=8ebb47823110',
  'current-analog-evaluation.js?v=892bf920caba',
  'package-index.js?v=745109fcf35d',
  'compare-previews.js?v=68ed6693a62a',
  'rnl-viewer.js?v=06c274d048ab',
  'probe-viewer.js?v=7a2e17acde18',
  'package-viewer.js?v=9602a9e1b0a0',
  'candidate-viewer.js?v=2910474426e8',
  'motion.js?v=21cc95c47527',
  'stage2-per-layout.js?v=beyonddrc-v85',
  'app.js?v=08717071a343',
]) {
  const script = document.createElement('script');
  script.async = false;
  script.src = 'docs/site/' + file;
  document.head.append(script);
}
