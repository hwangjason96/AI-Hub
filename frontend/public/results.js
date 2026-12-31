const $ = selector => document.querySelector(selector)
const time = value => new Date(value).toLocaleString()
const label = value => value[0].toUpperCase() + value.slice(1).replaceAll('_', ' ')

export function write(selector, text) {
  const node = $(selector)
  if (node.textContent !== text) node.textContent = text
}

export function state(run) {
  return run.final ? 'Final · ' + label(run.final.status) : label(run.status)
}

export function deviceLabel({ device, base_model }) {
  if (!device) return ''
  return [device === 'cuda' ? 'Graphics card' : 'CPU', base_model].filter(Boolean).join(' · ')
}

export function modelWarning(run) {
  if (!run.split || !run.base_model) return ''
  return 'The release date cannot prove what the base model has read. ' +
    'Check that the model predates the events you’re predicting.'
}

export function compact(value) {
  if (value == null) return '—'
  const [digits, power] = value.toExponential(3).split('e')
  if (+power < -4 || +power >= 6) return Number(digits) + 'e' + power
  return String(Number(value.toPrecision(4)))
}

function scores(run) {
  return 'Validation ' + compact(run.validation) + ' · Final ' + compact(run.final?.value)
}

export function historyRow(button, run) {
  if (!button.children.length) button.replaceChildren(document.createElement('span'), document.createElement('span'))
  button.firstChild.textContent = time(run.created_at) + ' · ' + run.head.slice(0, 8) + ' · ' + deviceLabel(run)
  button.lastChild.textContent = state(run) + ' · ' + scores(run)
}

function tick(x, y, value, anchor = 'end') {
  const node = document.createElementNS('http://www.w3.org/2000/svg', 'text')
  node.setAttribute('x', x)
  node.setAttribute('y', y)
  node.setAttribute('text-anchor', anchor)
  node.textContent = compact(value)
  return node
}

function chart(points, count) {
  const first = points[0]
  const last = points.at(-1)
  $('#loss').style.display = first ? '' : 'none'
  $('#values').hidden = !first
  if (!first) {
    write('#lossSummary', 'No loss reported yet.')
    $('#values tbody').replaceChildren()
    return
  }

  const lowest = points.reduce((a, b) => a.loss <= b.loss ? a : b)
  const low = lowest.loss
  const high = Math.max(...points.map(p => p.loss))
  const describe = p => compact(p.loss) + ' at step ' + p.step
  write('#lossSummary', 'First loss ' + describe(first) + ' · Latest ' + describe(last) +
    ' · Lowest ' + describe(lowest) + (count > points.length ?
      '\nSampled · Showing ' + points.length + ' of ' + count + ' points.' : ''))

  // Halve opposite extremes before subtraction if their range overflows.
  const scale = Number.isFinite(high - low) ? 1 : 0.5
  const range = high * scale - low * scale
  const y = loss => range ? 18 + (high * scale - loss * scale) / range * 130 : 83
  const x = step => last === first ? 245 : 102 + (step - first.step) / (last.step - first.step) * 286
  const ticks = [tick(96, y(low) + 5, low), tick(x(first.step), 168, first.step, 'start')]
  if (high !== low) ticks.push(tick(96, 23, high))
  if (last !== first) ticks.push(tick(388, 168, last.step))
  $('#ticks').replaceChildren(...ticks)
  $('#loss polyline').setAttribute('points', points.map(p => x(p.step) + ',' + y(p.loss)).join(' '))
  $('#loss circle').setAttribute('cx', x(last.step))
  $('#loss circle').setAttribute('cy', y(last.loss))

  const body = $('#values tbody')
  while (body.rows.length > points.length) body.deleteRow(-1)
  points.forEach(({ step, loss }, i) => {
    const row = body.rows[i] ?? body.insertRow()
    for (const [index, value] of [step, loss].entries()) {
      const cell = row.cells[index] ?? row.insertCell()
      if (cell.textContent !== String(value)) cell.textContent = value
    }
  })
}

export function results(run) {
  const { split, score, weights, final } = run
  const weightLabel = run.base_model ? 'Adapter weights' : 'Weights'
  write('#runState', time(run.created_at) + ' · ' + run.head.slice(0, 8) + ' · ' + label(run.status) +
    (final ? '\n' + state(run) : ''))
  write('#runError', run.error?.message ?? final?.error?.message ?? '')
  write('#metric', score.metric + ' · ' + score.direction + ' is better')
  write('#scores', scores(run))
  chart(run.metrics, run.metrics_count)
  write('#runInfo', [
    'Run ' + run.run_id, 'Commit ' + run.head, deviceLabel(run) + ' · Attempt ' + run.attempt,
    run.device === 'cuda' ? 'Limits: 8 GiB RAM · 14 GiB video memory above idle' : 'Limit: 6 GiB RAM',
    run.peak_vram_mib != null && 'Sampled peak video memory above idle (training and validation): ' + run.peak_vram_mib + ' MiB',
    run.model_id && 'Base model SHA-256 ' + run.model_id,
    run.released && 'Base model released ' + run.released,
    modelWarning(run),
    run.started_at && 'Started ' + time(run.started_at),
    run.finished_at && 'Finished ' + time(run.finished_at),
    split && 'Training before ' + split.validation_start,
    split && 'Validation from ' + split.validation_start + ' until before ' + split.final_start,
    split && 'Final from ' + split.final_start + ' until before ' + split.end,
    run.data_id && 'Data ' + run.data_id,
    weights ? weightLabel + ' ' + weights.bytes + ' bytes\nSHA-256 ' + weights.sha256 : 'No saved weights',
    final && 'Final requested ' + time(final.created_at),
    final?.started_at && 'Final started ' + time(final.started_at),
    final?.finished_at && 'Final finished ' + time(final.finished_at),
  ].filter(Boolean).join('\n'))
  write('#settings', JSON.stringify(run.config, null, 2))
  $('#diagnostics').hidden = run.output == null
  write('#diagnostics summary', run.truncated ? 'Training output · Output truncated' : 'Training output')
  write('#output', run.output || 'No output')
}
