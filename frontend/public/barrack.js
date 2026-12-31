import { initAutomate } from './automate.js'
import { initRuns } from './runs.js'
import { initTasks } from './tasks.js'

const $ = selector => document.querySelector(selector)
const form = $('#create')
const submit = $('#submitProject')
const edit = $('#editProject')
const archive = $('#archive')

function draft() {
  const fields = form.elements
  const trimmed = key => fields.namedItem(key).value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '')
  const name = trimmed('name')
  const goal = trimmed('goal')
  const metric = trimmed('metric')
  const direction = fields.direction.value
  const margin = fields.margin.valueAsNumber
  if (!/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(name))
    throw new Error('Start the name with a letter. Use up to 64 English letters, digits, underscores or hyphens.')
  if (!goal || [...goal].length > 16000) throw new Error('Enter a goal of 1–16,000 characters.')
  if (!metric || [...metric].length > 128) throw new Error('Enter a metric of 1–128 characters.')
  if (!['higher', 'lower'].includes(direction)) throw new Error('Choose a direction.')
  if (!Number.isFinite(margin) || margin < 0) throw new Error('Enter a finite margin of zero or more.')
  return JSON.stringify({ project_id: crypto.randomUUID(), name, goal, score: { metric, direction, margin } })
}

export function initBarrack(api) {
  const runs = initRuns(api)
  const tasks = initTasks(api, () => {
    runs.resume()
    automate.resume()
  }, (task, busy) => automate.taskChanged(task, busy))
  const automate = initAutomate(api, open, tasks, runs, message => {
    reservation = message
    $('#archiveLock').textContent = message ? message + ' Archive is unavailable.' : ''
    controls()
  })
  let reservation = ''
  let blocked = false
  let selected = null
  let selection = 0
  let listing = 0
  let request = null
  let creating = false
  const archiving = new Set()

  function controls() {
    edit.hidden = !request || creating || blocked
    submit.disabled = blocked || creating
    submit.textContent = creating ? 'Creating…' : request ? 'Retry' : 'Create project'
    form.querySelector('fieldset').disabled = !blocked && !!request
    archive.disabled = blocked || !!reservation || archiving.has(selected)
    for (const button of $('#projects').querySelectorAll('button')) {
      button.setAttribute('aria-current', button.dataset.id === selected)
    }
  }

  function block() {
    blocked = true
    automate.block()
    tasks.block()
    runs.block()
    $('#projectStatus').textContent = ''
    $('#projectListStatus').textContent = ''
    $('#createStatus').textContent = ''
    controls()
  }

  function select(id) {
    tasks.close()
    runs.close()
    automate.close()
    selected = id
    selection++
    $('#projectStatus').textContent = ''
    $('#welcome').hidden = id !== null
    form.hidden = id !== 'new'
    $('#project').hidden = true
    $('#barrack').scrollTop = 0
    controls()
  }

  function show(project) {
    const { name, goal, score, current_task } = project
    if (current_task.project_id !== project.project_id) {
      $('#projectStatus').textContent = 'Could not load this project’s task. Select the project again.'
      return
    }
    runs.open(project.project_id)
    tasks.open(project.project_id, current_task)
    automate.open(project.project_id)
    $('#projectName').textContent = name
    $('#goal').textContent = goal
    $('#score').textContent = score.metric + ' · ' + score.direction + ' is better · Margin ' + score.margin
    $('#project').hidden = false
  }

  async function open(id) {
    if (blocked) return
    select(id)
    const version = selection
    $('#projectStatus').textContent = 'Loading project…'
    try {
      const project = await api('projects/' + id, AbortSignal.timeout(12000))
      if (blocked || version !== selection || project.project_id !== id) return
      $('#projectStatus').textContent = ''
      show(project)
    } catch (error) {
      if (!blocked && version === selection)
        $('#projectStatus').textContent = error.code ? error.message : 'Could not load project. Select it again.'
    }
  }

  async function refresh() {
    if (blocked) return
    const version = ++listing
    try {
      const { projects } = await api('projects', AbortSignal.timeout(12000))
      if (blocked || version !== listing) return
      $('#projectListStatus').textContent = ''
      $('#circles').replaceChildren(...projects.map(({ project_id, name, letter, color }) => {
        const button = document.createElement('button')
        button.dataset.id = project_id
        button.textContent = letter
        button.title = name
        button.setAttribute('aria-label', name)
        button.style.backgroundColor = color
        button.onclick = () => open(project_id)
        return button
      }))
      if (selected && selected !== 'new' && !projects.some(p => p.project_id === selected))
        select(null)
      else controls()
    } catch (error) {
      if (!blocked && version === listing)
        $('#projectListStatus').textContent = error.code ? error.message : 'Could not load projects. Reopen Training Barrack to retry.'
    }
  }

  $('#plus').dataset.id = 'new'
  $('#plus').onclick = () => select('new')
  edit.onclick = () => {
    if (!request || creating || blocked) return
    request = null
    controls()
    $('#createStatus').textContent = 'The project may already exist. Check the project circles before submitting again.'
    refresh()
  }

  form.onsubmit = async event => {
    event.preventDefault()
    if (creating || blocked) return
    const status = $('#createStatus')
    try {
      request ??= draft()
    } catch (error) {
      status.textContent = error.message
      return
    }
    creating = true
    status.textContent = ''
    controls()
    try {
      const project = await api('projects', AbortSignal.timeout(15000), request)
      if (blocked) return
      request = null
      form.reset()
      if (selected === 'new') {
        select(project.project_id)
        show(project)
      }
      refresh()
    } catch (error) {
      if (blocked) return
      if (error.code) {
        request = null
        status.textContent = error.message
      } else {
        status.textContent = 'Delivery uncertain. Retry sends the original project request.'
      }
    } finally {
      creating = false
      controls()
    }
  }

  archive.onclick = async () => {
    const id = selected
    if (blocked || !confirm('Archive ' + $('#projectName').textContent + '? Its circle will be hidden. All files are kept.')) return
    archiving.add(id)
    controls()
    try {
      await api('projects/' + id + '/archive', AbortSignal.timeout(15000), {})
      if (blocked) return
      if (selected === id) select(null)
      $('#circles').querySelector('[data-id="' + id + '"]')?.remove()
      refresh()
    } catch (error) {
      if (!blocked && selected === id)
        $('#projectStatus').textContent = error.code === 'project_busy'
          ? 'Finish the current task and wait for any training or final run to finish before archiving.'
          : error.code ? error.message : 'Archive unconfirmed. Try Archive again.'
    } finally {
      archiving.delete(id)
      controls()
    }
  }
  return { refresh, block, resume() { tasks.resume(); runs.resume(); automate.resume() } }
}
