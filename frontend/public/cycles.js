import { compact, write } from './results.js'
import { stepHistory } from './tasks.js'

const $ = selector => document.querySelector(selector)
const names = { claude: 'Claude', gpt: 'GPT', gemini: 'Gemini' }
const models = Object.keys(names)
const time = at => new Date(at).toLocaleString()
const lines = items => items.filter(Boolean).join('\n')
const label = word => word[0].toUpperCase() + word.slice(1).replaceAll('_', ' ')
const calls = counts => 'Calls · ' + models.map(m => names[m] + ' ' + (counts[m] ?? 0)).join(' · ')

function node(tag, text) {
  const el = document.createElement(tag)
  if (text) el.textContent = text
  return el
}

function updateText(el, text) {
  if (el.textContent !== text) el.textContent = text
}

function button(text, click) {
  const el = node('button', text)
  el.onclick = click
  return el
}

// Keep disclosures, focus and any loaded task details when new rows arrive.
function rows(selector, items, key, update) {
  const parent = $(selector)
  const old = new Map(Array.from(parent.children, el => [el.dataset.id, el]))
  let previous
  for (const item of items) {
    const id = item[key]
    let row = old.get(id)
    if (!row) {
      row = node('details')
      row.dataset.id = id
      row.append(node('summary'), node('p'))
      if (previous) previous.after(row)
      else parent.prepend(row)
    }
    update(row, item, row.firstChild, row.children[1])
    old.delete(id)
    previous = row
  }
  for (const el of old.values()) el.remove()
}

function usage(readings) {
  const percent = window => window ? compact(window.used_percent) + '%' : 'unknown'
  const whole = w => w ? (w.used_percent < 80 ? Math.floor : Math.round)(w.used_percent) + '%' : 'unknown'
  write('#accounts summary', 'Weekly · ' + models.map(m => names[m] + ' ' + whole(readings[m].weekly)).join(' · '))
  write('#accounts div', lines(['Automate pauses at 80% weekly use, including your own calls.', ...models.map(m => {
    const u = readings[m]
    const show = w => percent(w) + (w?.reset_at ? ' · Resets ' + time(w.reset_at) : '')
    return lines(['\n' + names[m] + (u.observed_at ? ' · Checked ' + time(u.observed_at) : ''),
      'Week ' + show(u.weekly), '5 hours ' + show(u.five_hour), u.message])
  })]))
}

export function phase(cycle, task) {
  if (!cycle) return 'Running'
  const step = task?.task_id === cycle.task_id && task?.step
  return {
    task: step === 'minor' ? 'Trying Gemini’s small fix' : step ? label(step) : 'Working on the change',
    train: 'Training', baseline: 'Training the current version', compare: 'Comparing scores', undo: 'Undoing the change',
  }[cycle.phase]
}

function outcome(c, short = false) {
  if (!c.outcome) return phase(c)
  const name = label(c.outcome)
  if (short && (c.validation == null || c.comparison === 'changed')) return name
  if (c.comparison === 'changed') return name + ': inputs changed'
  if (c.validation == null) return name + (c.error ? ': ' + c.error.message : '')
  const before = c.baseline?.validation
  if (before == null) return name + ': ' + compact(c.validation)
  if (short) return name + ': ' + compact(before) + ' → ' + compact(c.validation)
  if (before === c.validation) return name + ': the score stayed at ' + compact(before)
  const verb = before > c.validation ? 'fell' : 'rose'
  const format = compact(before) === compact(c.validation) ? String : compact
  return name + ': the score ' + verb + ' from ' + format(before) + ' to ' + format(c.validation)
}

function question(seconds) {
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor(seconds / 60) % 60
  return 'Automation ran for ' + hours + (hours === 1 ? ' hour' : ' hours') +
    ' and ' + minutes + (minutes === 1 ? ' minute' : ' minutes') + '. Do you want an analysis of the workflow?'
}

export function historyView(api, send, runs, visible) {
  let cycles = [], next, current, head

  function taskButton(row, id, name) {
    if (!id || row.querySelector('[data-task="' + id + '"]')) return
    const info = node('p')
    info.setAttribute('role', 'status')
    const show = button(name + ' · ' + id.slice(0, 8), async () => {
      if (!visible() || show.hasAttribute('aria-busy')) return
      info.textContent = 'Loading task…'
      show.setAttribute('aria-busy', 'true')
      try {
        const task = await api('tasks/' + id, AbortSignal.timeout(12000))
        if (task.task_id !== id) throw new Error()
        info.textContent = lines([task.text, label(task.status), task.error?.message,
          stepHistory(task.steps), task.tests?.output, task.tag])
      } catch (error) {
        info.textContent = error.code ? error.message : 'Could not read task. Try again.'
      } finally {
        show.removeAttribute('aria-busy')
      }
    })
    show.dataset.task = id
    row.append(show, info)
  }

  function cycle(row, c, caption, body) {
    updateText(caption, 'Cycle ' + c.number + ' · ' + outcome(c) + ' · ' + time(c.started_at))
    updateText(body, lines([c.summary, c.error?.message, c.comparison && label(c.comparison),
      c.score && c.score.metric + ' · ' + c.score.direction + ' is better · Margin ' + compact(c.score.margin),
      c.baseline && 'Before ' + c.baseline.validation, c.validation != null && 'After ' + c.validation,
      c.base, c.head, c.tag, calls(c.calls), ...c.pending.map(f => f.message)]))
    taskButton(row, c.task_id, 'Task')
    taskButton(row, c.undo_task_id, 'Undo task')
    for (const [name, id] of [['Run', c.run_id], ['Baseline run', c.baseline?.run_id]]) {
      if (!id || row.querySelector('[data-run="' + id + '"]')) continue
      const view = button(name + ' · ' + id.slice(0, 8), () => runs.view(id))
      view.dataset.run = id
      row.append(view)
    }
  }

  function version(row, item, caption, body) {
    updateText(caption, (head === item.head ? 'Current · ' : '') + label(item.kind) +
      ' · ' + item.head.slice(0, 8) + ' · ' + time(item.merged_at))
    updateText(body, lines([item.head, item.tag]))
    if (!row.lastChild.matches('button')) {
      const restore = button('Return to version', () => {
        const main = head
        if (confirm('Return to version ' + item.head + '?\nCurrent main: ' + main +
          '\nThis adds a new commit with the earlier files. Nothing is deleted.'))
          send('return', { head: main, task_id: item.task_id })
      })
      restore.dataset.action = 'return'
      row.append(restore)
    }
    row.lastChild.hidden = !head || item.head === head
  }

  function session(row, s, caption, body) {
    const a = s.analysis
    updateText(caption, time(s.started_at) + ' · ' + (a.status === 'offered' ? 'Analysis' :
      s.finished_at ? label(a.status) : 'Active'))
    updateText(body, lines(['Cycles ' + s.cycles, calls(s.calls), 'Claude checks ' + s.probes,
      a.error?.message, a.text, a.status === 'offered' && question(s.elapsed_seconds)]))
    if (row.dataset.status === a.status) return
    row.dataset.status = a.status
    for (const b of row.querySelectorAll('button')) b.remove()
    for (const action of a.actions) {
      const b = button(action === 'decline' ? 'No' : a.status === 'offered' ? 'Yes' : 'Analyze',
        () => send('automation/analysis', { session_id: s.session_id, action }))
      b.dataset.action = action
      row.append(b)
    }
    if (a.status === 'offered') {
      row.open = true
      body.setAttribute('role', 'status')
    }
  }

  function render(data, older = false) {
    const ids = new Set(data.cycles.map(c => c.cycle_id))
    if (older) cycles.push(...data.cycles.filter(c => !cycles.some(old => old.cycle_id === c.cycle_id)))
    else {
      if (!data.next || !cycles.some(c => ids.has(c.cycle_id))) cycles = []
      cycles = [...data.cycles, ...cycles.filter(c => !ids.has(c.cycle_id))]
    }
    if (older || cycles.length === data.cycles.length) next = data.next
    if (!older) current = data.current
    rows('#cycleList', current ? [current, ...cycles] : cycles, 'cycle_id', cycle)
    write('#cycleNotice', cycles.length || current ? '' : 'No cycles yet.')
    $('#olderCycles').hidden = !next
    if (older) return
    const phone = matchMedia('(max-width: 480px)').matches
    write('#cycles > summary', cycles.length ? 'Cycles · ' + (phone ? '' : 'Latest: ') +
      outcome(cycles[0], phone) : 'Cycles')
    usage(data.usage)
    head = data.versions.head
    write('#versions p', head ? 'Main · ' + head : 'Main is unavailable.')
    rows('#versions div', data.versions.items, 'task_id', version)
    const offered = data.sessions.filter(s => s.analysis.status === 'offered')
    rows('#offers', offered, 'session_id', session)
    const reports = data.sessions.filter(s => s.analysis.status !== 'offered')
    rows('#reports div', reports, 'session_id', session)
    write('#reports summary', reports.length ? 'Reports · ' +
      (reports[0].finished_at ? label(reports[0].analysis.status) : 'Active session') : 'Reports · None yet')
  }
  return { render, get next() { return next } }
}
