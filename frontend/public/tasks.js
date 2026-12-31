import { sources } from './panels.js'

const $ = selector => document.querySelector(selector)
const input = $('#modify textarea')
const submit = $('#modify .send')
const terminal = new Set(['merged', 'rejected', 'discarded', 'cancelled', 'failed'])
const labels = {
  start: 'Start build', approve: 'Approve plan', reject: 'Reject plan',
  fix: 'Fix findings', merge: 'Merge', discard: 'Discard changes',
  wait: 'Wait for reset', resume: 'Resume', cancel: 'Cancel task',
}
const destructive = new Set(['reject', 'discard', 'cancel'])
const model = { gpt: 'GPT', claude: 'Claude', gemini: 'Gemini' }
const label = value => value[0].toUpperCase() + value.slice(1).replaceAll('_', ' ')
const round = n => n ? 'Fix round ' + n : 'Initial round'

function write(selector, text) {
  const node = $(selector)
  if (node.textContent !== text) node.textContent = text
}

function problem(error, caller) {
  if (!error) return ''
  return (error.model && error.model !== caller ? model[error.model] + ' · ' : '') + error.message +
    (error.reset_at ? '\nResets ' + new Date(error.reset_at).toLocaleString() : '')
}

function taskError(task) {
  const summary = problem(task.error)
  if (task.error?.code !== 'all_writers_failed') return summary
  const failures = task.steps.filter(s => s.round === task.round && s.step === task.step &&
    s.status === 'failed' && s.model)
  return [summary, ...failures.map(s => model[s.model] + ' · ' + s.error.message)].join('\n')
}

function crossingLines(steps, index) {
  const { crossing, model: writer } = steps[index]
  const votes = steps.filter(s => s.step === 'vote' && s.proposal === index)
  const lines = [
    'Crossing · ' + model[writer] + ' · ' + label(crossing.status),
    crossing.reason, 'Outside paths', ...crossing.paths.map(path => '  ' + path),
  ]
  for (const s of votes) {
    lines.push(['Vote', model[s.model] ?? 'Hub', s.vote ? label(s.vote.vote) : label(s.status),
      s.vote?.reason ?? problem(s.error, s.model)].filter(Boolean).join(' · '))
  }
  for (const voter of ['claude', 'gpt', 'gemini']) {
    if (voter !== writer && !votes.some(s => s.model === voter))
      lines.push(model[voter] + (crossing.status === 'pending' ? ' · Not yet asked' : ' · Not asked'))
  }
  return lines
}

export function stepHistory(steps) {
  const previous = new Map()
  const lines = []
  for (const [index, s] of steps.entries()) {
    // Vote attempts appear with their proposal, including retries and hub errors.
    if (s.step === 'vote' && steps[s.proposal]?.crossing) continue
    if (s.model && (s.step === 'compute' || s.step === 'visual')) {
      const key = s.round + '/' + s.step
      const last = previous.get(key)
      if (last?.status === 'failed' && last.model !== s.model)
        lines.push('Handoff · ' + model[last.model] + ' to ' + model[s.model])
      previous.set(key, s)
    }
    lines.push([round(s.round), label(s.step), model[s.model], label(s.status),
      problem(s.error, s.model)].filter(Boolean).join(' · '))
    if (s.crossing) lines.push(...crossingLines(steps, index))
  }
  return lines.join('\n')
}

function auditCaption(report, steps) {
  const audits = steps.filter(s => s.step === 'audit' && s.status === 'completed')
  const minor = steps.some(s => s.step === 'minor' && s.status === 'completed' && s.head === report.head)
  const reviewer = (audits.findLast(s => s.head === report.head) ?? (minor && audits.at(-1)))?.model
  return ['Audit', label(report.verdict), 'Findings: ' + report.findings.length,
    reviewer && 'Audited by ' + model[reviewer],
    reviewer === 'claude' && 'Gemini wrote part of this change'].filter(Boolean).join(' · ')
}

// Keep each disclosure and its scroll container alive across revisions.
function section(name) {
  const details = document.createElement('details')
  const summary = document.createElement('summary')
  const body = document.createElement('pre')
  body.tabIndex = 0
  body.setAttribute('aria-label', name)
  if (name === 'Diff' || name === 'Tests') body.className = 'code'
  details.append(summary, body)
  $('#artifacts').append(details)
  let previous
  return (text, caption = name) => {
    if (caption && summary.textContent !== caption) summary.textContent = caption
    if (previous === text) return
    previous = text
    details.hidden = text == null
    const top = body.scrollTop
    const left = body.scrollLeft
    if (name === 'Critique' && text) {
      body.replaceChildren()
      sources(body, text)
    } else body.textContent = text
    body.scrollTop = top
    body.scrollLeft = left
  }
}

function review() {
  $('#artifacts').replaceChildren()
  const request = section('Request')
  const progress = section('Steps')
  const proposal = section('Plan')
  const critique = section('Critique')
  const diff = section('Diff')
  const tests = section('Tests')
  const audit = section('Audit')
  return task => {
    const { plan, waiting_on, steps, tests: run, audit: report } = task
    write('#currentTask', [label(task.type), label(task.status), task.step === 'minor' ? 'Trying Gemini’s small fix' : task.step && label(task.step),
      task.round && round(task.round)].filter(Boolean).join(' · '))
    write('#taskInfo', [
      task.type !== 'return' && task.calls + ' of ' + (task.call_limit ?? 11) + ' calls',
      waiting_on && 'Waiting on ' + waiting_on.name + ' · ' + label(waiting_on.status),
      task.tag && 'Tag: ' + task.tag,
    ].filter(Boolean).join('\n'))
    write('#taskError', taskError(task))
    request(task.text)
    progress(steps.length ? stepHistory(steps) : null, 'Steps (' + steps.length + ')')
    proposal(plan && [
      'Summary\n' + plan.summary, 'API\n' + (plan.api ?? 'Unchanged'),
      'Compute\n' + (plan.compute ?? 'Unchanged'), 'Visual\n' + (plan.visual ?? 'Unchanged'),
      'Risks\n' + (plan.risks.map(r => '• ' + r).join('\n') || 'None listed'),
    ].join('\n\n'))
    critique(task.critique)
    diff(task.diff === '' ? 'No changes' : task.diff)
    tests(run && (run.output || 'No output'), run && [
      'Tests', label(run.status), run.reason && label(run.reason),
      run.exit_code != null && 'Exit ' + run.exit_code, run.truncated && 'Output truncated',
    ].filter(Boolean).join(' · '))
    audit(report && (report.findings.map(f => [
      [label(f.severity), label(f.layer), f.path].filter(Boolean).join(' · '),
      f.message, f.fix && 'Suggested fix: ' + f.fix,
    ].filter(Boolean).join('\n')).join('\n\n') || 'No findings'),
    report && auditCaption(report, steps))
  }
}

export function initTasks(api, merged, changed) {
  const projects = new Map()
  let current, blocked = false
  let reservation = ''
  let timer, controller, render, displayed

  function controls() {
    if (!current) return
    const { task, draft, pending, sending, message, modifying, refreshing } = current
    const locked = blocked || sending || !!pending || refreshing
    const busy = !!reservation || !task || !terminal.has(task.status)
    const long = [...draft].length > 16000
    if (input.value !== draft) input.value = draft
    input.disabled = !blocked && (busy || (refreshing && modifying))
    input.readOnly = blocked || !!(modifying && (sending || pending))
    submit.disabled = locked || busy || long || !draft.trim()
    for (const button of $('#decisions').children) button.disabled = locked
    $('#retryTask').hidden = blocked || sending || !pending || modifying
    $('#editModify').hidden = $('#retryModify').hidden = blocked || sending || !pending || !modifying
    const status = blocked ? '' : sending ? 'Sending…' : refreshing ? 'Refreshing task…' : message
    write('#decisionStatus', modifying ? '' : status)
    const reason = reservation ? reservation + ' Modify is unavailable.' :
      busy ? 'Finish the current task before modifying this project.' :
      long ? 'Shorten the request to 16,000 characters.' : ''
    write('#modifyStatus', [modifying && status, reason].filter(Boolean).join(' '))
  }

  function display(task) {
    if (displayed?.task_id !== task.task_id) render = review()
    if (displayed !== task) render(task)
    if (!displayed || displayed.actions.join() !== task.actions.join()) {
      $('#decisions').replaceChildren(...task.actions.map(action => {
        const button = document.createElement('button')
        button.textContent = labels[action]
        if (destructive.has(action)) button.className = 'danger'
        button.onclick = () => {
          const { task_id, version } = displayed
          if (destructive.has(action) && !confirm(labels[action] + '?')) return
          send(current, 'tasks/' + task_id + '/actions', { action_id: crypto.randomUUID(), version, action })
        }
        return button
      }))
    }
    displayed = task
    changed(task, !terminal.has(task.status))
    controls()
  }

  function stop() {
    clearTimeout(timer)
    controller?.abort()
    controller = null
  }

  function visible() {
    return current && !blocked && !document.hidden && !$('#barrack').hidden
  }

  // Modify starts from a terminal task. Only a project read can reveal its successor.
  function uncertainModify(state) {
    return state.modifying && state.pending && !state.sending
  }

  function needsPoll() {
    return current.refreshing || current.reloadProject || uncertainModify(current) || !terminal.has(current.task.status)
  }

  function schedule(delay) {
    if (visible() && needsPoll())
      timer = setTimeout(() => poll(delay), delay)
  }

  async function poll(delay = 1000) {
    stop()
    if (!visible()) return
    const state = current
    const read = controller = new AbortController()
    const timeout = setTimeout(() => read.abort(), 12000)
    try {
      const projectRead = state.reloadProject || uncertainModify(state)
      const task = projectRead
        ? (await api('projects/' + state.id, read.signal)).current_task
        : await api('tasks/' + state.idToRead, read.signal)
      if (controller !== read || !visible()) return
      write('#pollStatus', '')
      if (task.project_id === state.id && (projectRead || task.task_id === state.idToRead)) {
        const refreshing = state.refreshing
        if (accept(state, task) && (refreshing || displayed !== state.task)) {
          if (task.status === 'merged' && (displayed.status !== 'merged' || displayed.task_id !== task.task_id)) merged()
          display(state.task)
        }
      }
      schedule(1000)
    } catch (error) {
      if (controller !== read || !visible()) return
      write('#pollStatus', error.code ? error.message : 'Connection lost. Reconnecting…')
      if (error.code) {
        state.refreshing = state.reloadProject = false
        state.floor = null
        state.idToRead = state.task.task_id
        controls()
      } else schedule(Math.min(30000, delay * 2))
    } finally {
      clearTimeout(timeout)
    }
  }

  function reconcile(state) {
    if (!state.pending || state.sending) return
    const { original, body } = state.pending
    const { task_id, version, actions } = state.task
    const same = task_id === original
    if (same && (state.modifying || version <= body.version)) return
    state.pending = null
    state.message = same && actions.length ? 'Task changed. Review the latest state and decide again.' : ''
    if (task_id === body.task_id && state.draft === body.prompt) state.draft = ''
  }

  // A receipt can arrive before the corresponding snapshot, or after a newer poll.
  function accept(state, task) {
    if (state.floor && task.task_id === state.floor.task_id && task.version < state.floor.version) return false
    // A project read can still show the previous task just after Modify.
    if (state.floor && task.task_id !== state.floor.task_id && task.task_id === state.task.task_id) return false
    if (task.task_id === state.task?.task_id && task.version < state.task.version) return false
    if (task.task_id !== state.task?.task_id || task.version !== state.task.version) state.task = task
    reconcile(state)
    state.idToRead = task.task_id
    state.floor = null
    state.refreshing = state.reloadProject = false
    return true
  }

  async function send(state, path, body) {
    if (blocked || state.sending) return
    if (uncertainModify(state) || state.reloadProject) {
      stop()
      state.reloadProject = false
    }
    state.sending = true
    state.modifying = 'prompt' in body
    // Save the task on screen as well as the request. A replay may refer
    // to a task that has already been superseded in another tab.
    state.pending ??= { path, body, original: state.task.task_id }
    const { original } = state.pending
    const taskId = body.task_id ?? original
    controls()
    try {
      const receipt = await api(path, AbortSignal.timeout(15000), body)
      if (receipt.task_id !== taskId ||
          receipt.version !== (body.version ?? 0) + 1) throw new Error('Invalid receipt')
      state.pending = null
      state.message = ''
      if (state.modifying && state.draft === body.prompt) state.draft = ''
      if (state.task.task_id !== original && state.task.task_id !== taskId) return
      state.floor = receipt
      state.idToRead = receipt.task_id
      state.refreshing = true
    } catch (error) {
      if (!error.code) {
        const name = state.modifying ? 'Modify' : labels[body.action]
        state.message = name + ' delivery uncertain. Retry sends the original request.'
      } else {
        state.pending = null
        state.message = error.message
        if (original === state.task.task_id && ['stale_task', 'action_not_allowed'].includes(error.code)) {
          state.message = 'Task changed. Review the latest state and decide again.'
          state.floor = { task_id: state.task.task_id, version: body.version + (error.code === 'stale_task' ? 1 : 0) }
          state.refreshing = true
        }
        if (error.code === 'project_busy') {
          state.message = 'This project already has an unfinished task.'
          state.refreshing = state.reloadProject = true
        }
      }
    } finally {
      state.sending = false
      // A poll may have advanced the task while the POST was in flight.
      reconcile(state)
      if (current === state) {
        controls()
        if (state.refreshing) poll()
        else if (uncertainModify(state)) schedule(1000)
      }
    }
  }

  input.oninput = () => {
    current.draft = input.value
    if (current.modifying && !current.pending) current.message = ''
    controls()
  }
  input.onkeydown = event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault()
      $('#modify').requestSubmit()
    }
  }
  $('#modify').onsubmit = event => {
    event.preventDefault()
    if (!submit.disabled) send(current, 'projects/' + current.id + '/tasks',
      { task_id: crypto.randomUUID(), prompt: current.draft })
  }
  $('#retryTask').onclick = $('#retryModify').onclick = () => {
    const { path, body } = current.pending
    send(current, path, body)
  }

  $('#editModify').onclick = () => {
    current.pending = null
    current.message = 'The original request may already have been accepted. Check the current task before sending again.'
    current.reloadProject = true
    controls()
    poll()
  }

  function open(id, task) {
    current = projects.get(id) ?? { id, draft: '', message: '', sending: false }
    projects.set(id, current)
    const fresh = accept(current, task)
    write('#pollStatus', '')
    display(current.task)
    if (fresh) schedule(1000)
    else poll()
  }

  function resume() {
    stop()
    if (visible() && needsPoll()) poll()
  }
  document.addEventListener('visibilitychange', resume)
  window.addEventListener('pageshow', event => { if (event.persisted) resume() })
  return {
    open, resume,
    reserve(message) { reservation = message; controls() },
    follow(id, receipt) {
      if (!current || current.task.task_id === id || current.floor?.task_id === id) return
      if (receipt) {
        current.floor = receipt
        current.idToRead = id
        current.refreshing = true
      } else {
        current.reloadProject = true
      }
      controls()
      poll()
    },
    close() { stop(); current = null },
    block() { blocked = true; stop(); write('#pollStatus', ''); controls() },
  }
}
