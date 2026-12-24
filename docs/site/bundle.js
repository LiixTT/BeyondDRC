// Load the static snapshots and their viewers in dependency order.
for (const file of [
  'task-names.js?v=a9faeb7b1a53',
  'candidates.js?v=26f00a3d866c',
  'current-analog-evaluation.js?v=892bf920caba',
  'package-index.js?v=c04504b531fc',
  'compare-previews.js?v=68ed6693a62a',
  'rnl-viewer.js?v=9f8780f54801',
  'probe-viewer.js?v=7a2e17acde18',
  'package-viewer.js?v=9602a9e1b0a0',
  'candidate-viewer.js?v=999c4c844b56',
  'motion.js?v=21cc95c47527',
  'stage2-per-layout.js?v=beyonddrc-v85',
  'app.js?v=f557c5c2974d',
]) {
  const script = document.createElement('script');
  script.async = false;
  script.src = 'docs/site/' + file;
  document.head.append(script);
}
