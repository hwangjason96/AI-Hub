import { historyView, phase } from './cycles.js'
import { write } from './results.js'

const $ = selector => document.querySelector(selector)
const toggle = $('#automate')
const time = at => new Date(at).toLocaleString()
const names = { gpt: 'GPT', gemini: 'Gemini', claude: 'Claude' }
const path = id => 'projects/' + id + '/'
const reporting = s => ['queued', 'running'].includes(s.analysis.status)

function describe({ setting: s, current }, task) {
  const blocker = s.waiting_on
  if (s.status === 'paused') return 'Paused · ' + s.pauses.map(p => [
    names[p.model] && !p.message.startsWith(names[p.model]) && names[p.model], p.message, p.reset_at && 'Resets ' + time(p.reset_at),
    p.check_at && p.check_at !== p.reset_at && 'Next check ' + time(p.check_at),
  ].filter(Boolean).join(' · ')).join('\n')
  if (s.status === 'waiting') return [
    blocker && 'Waiting for ' + blocker.name + ' · ' + blocker.kind + ' · ' + blocker.status.replaceAll('_', ' '),
    Date.parse(s.next_at) > Date.parse(s.server_at) && 'Next cycle ' + time(s.next_at),
  ].filter(Boolean).join(' · ') || 'Waiting to start'
  if (s.status === 'stopping') return 'Stopping after this step'
  if (s.status === 'checking') return 'Checking the project and account limits'
  if (s.status === 'running') return phase(current, task)
  return s.reason?.message ?? 'Off · Start a cycle every hour without approvals.'
}

export function initAutomate(api, openProject, tasks, runs, archive) {
  const projects = new Map()
  let project, data, history, task, busy, read, page, timer, tick, deadline
  let floor = 1, blocked = false, ready = false, reservation = ''
  const visible = () => project && !blocked && !document.hidden && !$('#barrack').hidden
  const mine = () => !!project && data?.setting.owner?.project_id === project.id
  const returning = () => busy && task?.type === 'return'

  function reserve(message) {
    if (message === reservation) return
    reservation = message
    tasks.reserve(message)
    runs.reserve(message)
    archive(message)
  }

  // A read can settle a request even before its POST finishes.
  function reconcile() {
    const pending = project?.pending
    if (!pending) return
    const { route, body, originalTask } = pending
    const settled = route === 'return' ? task.task_id !== originalTask :
      route === 'automation' ? data?.setting.version > body.version :
      data && !data.sessions.find(s => s.session_id === body.session_id)?.analysis.actions.includes(body.action)
    if (settled) {
      project.pending = null
      project.message = ''
    }
  }

  function controls() {
    reconcile()
    const s = data?.setting
    const locked = blocked || !ready || !!project?.pending
    const state = !mine() ? 'Off' : s.status === 'paused' ? 'Paused' : s.status === 'stopping' ? 'Stopping' : 'On'
    write('#automate', project ? 'Automate · ' + state : 'Automate')
    toggle.setAttribute('aria-pressed', String(mine()))
    toggle.disabled = locked || !s?.actions.includes(mine() ? 'off' : 'on') || (!mine() && busy)
    $('#resumeAuto').hidden = !s?.actions.includes('resume')
    $('#resumeAuto').disabled = locked
    $('#openOwner').hidden = !s?.owner || mine()
    $('#openOwner').disabled = blocked
    $('#olderCycles').disabled = blocked || !!page || !ready
    $('#retryAuto').hidden = blocked || !project?.pending || project.pending.sending || !!project.pending.receipt
    write('#autoNotice', blocked ? '' : project?.pending?.sending ? 'Sending…' : project?.message ?? '')
    const occupied = mine() || busy || ['project_busy', 'run_busy'].includes(s?.reason?.code)
    for (const b of document.querySelectorAll('#automation [data-action]'))
      b.disabled = locked || (b.dataset.action === 'return' && occupied)
    reserve(mine() ? 'Automate owns this project.' :
      returning() || project?.pending?.route === 'return' ? 'Returning to a version.' :
      project && ((!data && !project.unavailable) || project.starting) ? 'Checking Automate.' :
      project?.pending?.body.action === 'on' ? 'Checking whether Automate is on.' : '')
    if (!s) return
    const other = s.owner && !mine()
    write('#autoState', (other ? 'Automate is on for ' + s.owner.name + '. ' : '') +
      describe(data, task) + (other && s.reason && s.reason.code !== 'automation_busy' ? ' ' + s.reason.message : ''))
  }

  function stop() {
    clearTimeout(timer)
    clearInterval(tick)
    read?.abort()
    page?.abort()
    read = page = null
  }

  function countdown() {
    const left = Math.ceil((deadline - performance.now()) / 1000)
    write('#countdown', left > 0 ? ' · ' + Math.floor(left / 60) + ':' +
      String(left % 60).padStart(2, '0') + ' left' : '')
  }

  function schedule() {
    clearTimeout(timer)
    clearInterval(tick)
    if (!visible() || !data) return
    const s = data.setting
    const dates = s.status === 'waiting' ? [s.next_at] :
      s.status === 'paused' ? s.pauses.map(p => p.check_at ?? p.reset_at) : []
    const waits = dates.map(d => Date.parse(d) - Date.parse(s.server_at)).filter(ms => ms > 0)
    const wait = Math.min(...waits)
    const active = ['running', 'checking', 'stopping'].includes(s.status) ||
      (s.status === 'waiting' && !waits.length) || returning() || project.pending ||
      data.sessions.some(reporting) || (s.status === 'paused' && ['train', 'baseline', 'undo'].includes(data.current?.phase))
    deadline = performance.now() + wait
    if (waits.length) {
      countdown()
      tick = setInterval(countdown, 1000)
    } else write('#countdown', '')
    timer = setTimeout(refresh, Math.min(active ? 2000 : 30000, wait))
  }

  function follow(previous) {
    // Finished cycles can appear between polls. A project read also catches
    // handoffs without replacing a newer manual task with an old cycle.
    const cycle = data.current ?? data.cycles[0]
    const prior = previous?.current ?? previous?.cycles[0]
    const id = cycle?.undo_task_id ?? cycle?.task_id
    const receipt = project.pending?.receipt
    if (receipt) {
      tasks.follow(receipt.task_id, receipt)
    } else if (project.pending?.route === 'return' && !project.pending.sending) {
      tasks.follow(null)
    } else if (id && task.task_id !== id && (data.current || (previous && id !== (prior?.undo_task_id ?? prior?.task_id)))) {
      tasks.follow(id, data.current ? { task_id: id, version: 1 } : null)
    }
    const newRun = previous && cycle?.run_id !== prior?.run_id
    if (cycle?.run_id && (newRun || ((data.current || previous?.current) && !runs.has(cycle.run_id))))
      runs.follow(cycle.run_id)
  }

  async function refresh() {
    clearTimeout(timer)
    read?.abort()
    if (!visible()) return
    const request = read = new AbortController()
    try {
      const snapshot = await api(path(project.id) + 'automation',
        AbortSignal.any([request.signal, AbortSignal.timeout(12000)]))
      if (read !== request || !visible()) return
      if (snapshot.setting.version < floor) {
        timer = setTimeout(refresh, 2000)
        return
      }
      floor = snapshot.setting.version
      const previous = data
      data = snapshot
      project.unavailable = project.starting = false
      ready = true
      write('#autoRead', '')
      history.render(data)
      $('#autoData').hidden = false
      controls()
      follow(previous)
      schedule()
    } catch (error) {
      if (read !== request || !visible()) return
      project.unavailable = true
      controls()
      if (error.code === 'not_found') {
        write('#autoRead', 'Automate is unavailable.')
        return
      }
      write('#autoRead', error.code ? error.message : 'Could not refresh Automate. Retrying in 30 seconds.')
      timer = setTimeout(refresh, 30000)
    }
  }

  $('#olderCycles').onclick = async () => {
    const request = page = new AbortController()
    const cursor = history.next
    controls()
    try {
      const snapshot = await api(path(project.id) + 'automation?before=' + cursor,
        AbortSignal.any([request.signal, AbortSignal.timeout(12000)]))
      if (page !== request || cursor !== history.next || snapshot.setting.version < floor) return
      const count = $('#cycleList').children.length
      history.render(snapshot, true)
      $('#cycleList').children[count]?.firstChild.focus()
    } catch (error) {
      if (page === request) write('#cycleNotice', error.code ? error.message : 'Could not load older cycles. Try again.')
    } finally {
      if (page === request) {
        page = null
        controls()
      }
    }
  }

  async function send(route, fields) {
    if (!visible() || project.pending?.sending || (route && project.pending)) return
    const state = project
    state.pending ??= { route, originalTask: task.task_id, body: { action_id: crypto.randomUUID(), ...fields } }
    const pending = state.pending
    const { route: endpoint, body } = pending
    pending.sending = true
    controls()
    try {
      const result = await api(path(state.id) + endpoint, AbortSignal.timeout(15000), body)
      if (state.pending !== pending) return
      if (endpoint === 'return') {
        if (!result.task_id || result.version !== 1) throw new Error()
        pending.receipt = result
      } else {
        if (result.project_id !== state.id || !result.session_id) throw new Error()
        if (body.session_id && body.session_id !== result.session_id) throw new Error()
        if (body.version) {
          if (!Number.isSafeInteger(result.version) || result.version <= body.version) throw new Error()
          floor = Math.max(floor, result.version)
          state.starting = body.action === 'on'
        }
      }
      if (!pending.receipt) state.pending = null
      state.message = ''
    } catch (error) {
      if (state.pending !== pending) return
      if (error.code) {
        state.pending = null
        state.message = error.message
        if (error.code === 'stale_automation') floor = Math.max(floor, body.version + 1)
      } else state.message = 'Delivery uncertain. Retry sends the original request.'
    }
    pending.sending = false
    if (project === state && !blocked) {
      if (!state.pending || pending.receipt) ready = false
      controls()
      if (state.pending && endpoint === 'return' && !pending.receipt) {
        tasks.follow(null)
        schedule()
      } else {
        if (pending.receipt) tasks.follow(pending.receipt.task_id, pending.receipt)
        refresh()
      }
    } else if (!blocked && data && data.setting.version < floor) {
      ready = false
      controls()
      refresh()
    }
  }

  const act = action => send('automation', { version: data.setting.version, action })
  toggle.onclick = () => act(mine() ? 'off' : 'on')
  $('#resumeAuto').onclick = () => act('resume')
  $('#openOwner').onclick = () => openProject(data.setting.owner.project_id)
  $('#retryAuto').onclick = () => send()

  function resume() {
    stop()
    refresh()
  }

  document.addEventListener('visibilitychange', resume)
  window.addEventListener('pageshow', event => { if (event.persisted) resume() })
  return {
    resume,
    taskChanged(value, unfinished) {
      const wasReturning = returning()
      task = value
      busy = unfinished
      if (!project) return
      controls()
      if (wasReturning && task.status !== 'merged' && !returning() && !task.automatic && !mine()) refresh()
    },
    open(id) {
      project = projects.get(id) ?? { id }
      projects.set(id, project)
      history = historyView(api, send, runs, visible)
      controls()
      refresh()
    },
    close() {
      stop()
      project = data = task = history = null
      ready = busy = false
      $('#autoData').hidden = true
      for (const el of document.querySelectorAll('#automation details')) el.open = false
      for (const selector of ['#offers', '#versions div', '#reports div', '#cycleList'])
        $(selector).replaceChildren()
      for (const id of ['autoState', 'autoRead', 'countdown', 'cycleNotice']) write('#' + id, '')
      controls()
    },
    block() {
      blocked = true
      stop()
      write('#autoRead', '')
      controls()
      for (const b of document.querySelectorAll('#automation button')) b.disabled = true
    },
  }
}
