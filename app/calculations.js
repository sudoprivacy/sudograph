// Project the checked job rather than treating the first job as a global total.
for (const key of Object.keys(BUNDLE.calculation_views || {})) {
  const option = document.createElement('option');
  option.value = 'calculation:' + key;
  option.textContent = t('计算轨迹') + ' · ' + key.replace(/\|$/, '').replace(/:$/, '');
  $('projection').appendChild(option);
}

function currentCalculation() {
  if (state.projection.startsWith('calculation:')) {
    return BUNDLE.calculation_views[state.projection.slice('calculation:'.length)];
  }
}

async function openCalculation(job, key, node) {
  navigationBegin();
  await openReviewView('calculation:' + job + ':' + key);
  state.focus = node;
  await draw();
  const chosen = view().nodes.find(n => n.id === node);
  if (chosen) select(chosen);
}

function calculationButton(job, key, name) {
  const node = BUNDLE.execution.jobs[job].views[key].nodes.find(n => n.id === name);
  if (!node) return;
  const button = document.createElement('button');
  button.dataset.calculationNode = name;
  button.textContent = [t('计算轨迹'), job, key.split('|')[0], bt(node.label)].filter(Boolean).join(' · ');
  button.onclick = () => openCalculation(job, key, name);
  $('panel').appendChild(button);
}

function calculationLinks(n) {
  for (const ref of n.calculation_refs || []) {
    for (const key of Object.keys(BUNDLE.execution.jobs[ref.job].views)) {
      calculationButton(ref.job, key, ref.node);
    }
  }
}

function calculationInputs(n) {
  if (!currentCalculation()) return;
  const [, job, key] = state.projection.split(':');
  const inputs = BUNDLE.ui.calculation_inputs[job]?.[n.id];
  if (!Array.isArray(inputs)) return;
  for (const [kind, id, name] of inputs) {
    if (kind === 'node') {
      calculationButton(id, id === job ? key : '|', name);
    } else {
      const field = schemaNodes.get(name || id);
      const button = document.createElement('button');
      button.dataset.calculationSource = field.id;
      button.textContent = t('查看源记录') + ' · ' + schemaNodes.get(id).name +
        (name ? '.' + field.column : '');
      button.onclick = () => showSourceRecords(id, 0, name ? field.column : null);
      $('panel').appendChild(button);
    }
  }
}
