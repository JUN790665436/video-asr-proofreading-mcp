import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { randomBytes } from 'node:crypto'

export const name = 'video-asr-transcribe'
export const inject = ['tools']
const HERE = dirname(fileURLToPath(import.meta.url))
const WORKER = join(HERE, 'scripts', 'asr_worker.py')
const PYTHON = process.env.VIDEO_TOOLS_PYTHON || (process.platform === 'win32' ? 'python.exe' : 'python3')
const OUTPUT_ROOT = process.env.VIDEO_ASR_OUTPUT_ROOT || join(process.env.USERPROFILE || process.env.HOME || '.', 'video-tools-output', 'asr')
const active = new Set()
const timers = new Set()

function runWorker(args, timeoutMs = 40 * 60 * 1000) {
  return new Promise((resolve, reject) => {
    if (!existsSync(PYTHON)) return reject(new Error(`找不到视频工具 Python：${PYTHON}`))
    const child = spawn(PYTHON, ['-u', WORKER, ...args], {
      windowsHide: true,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1', VIDEO_TOOLS_MODEL_CACHE: process.env.VIDEO_TOOLS_MODEL_CACHE || join(process.env.USERPROFILE || process.env.HOME || '.', '.cache', 'video-tools-models') },
    })
    active.add(child)
    let out = '', err = ''
    child.stdout.setEncoding('utf8'); child.stderr.setEncoding('utf8')
    child.stdout.on('data', d => { out += d; if (out.length > 8 * 1024 * 1024) child.kill() })
    child.stderr.on('data', d => { err += d; if (err.length > 2 * 1024 * 1024) err = err.slice(-1024 * 1024) })
    const timer = setTimeout(() => { try { child.kill() } catch {} ; reject(new Error(`视频转写超时（${Math.round(timeoutMs / 1000)} 秒）`)) }, timeoutMs)
    timers.add(timer)
    child.on('error', e => { active.delete(child); timers.delete(timer); clearTimeout(timer); reject(new Error('无法启动视频转写进程：' + e.message)) })
    child.on('close', code => {
      active.delete(child); timers.delete(timer); clearTimeout(timer)
      let result = null
      for (const line of out.trim().split(/\r?\n/).reverse()) { try { const x = JSON.parse(line); if (x && typeof x === 'object') { result = x; break } } catch {} }
      if (code !== 0 || !result || result.ok === false) {
        const detail = result?.error || err.trim().slice(-2600) || out.trim().slice(-1000) || ('exit ' + code)
        return reject(new Error(detail))
      }
      resolve({ result, log: err })
    })
  })
}

function jobDir(jobId) {
  if (typeof jobId !== 'string' || !/^[A-Za-z0-9_-]{4,80}$/.test(jobId)) throw new Error('jobId 格式不对')
  return join(OUTPUT_ROOT, jobId)
}
function loadJob(jobId) {
  const dir = jobDir(jobId)
  const rawPath = join(dir, 'raw.json')
  if (!existsSync(rawPath)) throw new Error('找不到该转写任务：' + jobId)
  const raw = JSON.parse(readFileSync(rawPath, 'utf8'))
  let corrected = null
  try { corrected = JSON.parse(readFileSync(join(dir, 'corrected.json'), 'utf8')) } catch {}
  let review = null
  try { review = JSON.parse(readFileSync(join(dir, 'review.json'), 'utf8')) } catch {}
  return { dir, raw, corrected, review }
}
function fmtTime(t) {
  t = Number(t) || 0; const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t - h * 3600 - m * 60
  return (h ? String(h).padStart(2, '0') + ':' : '') + String(m).padStart(2, '0') + ':' + s.toFixed(3).padStart(6, '0')
}
function srtTime(t) {
  const ms = Math.round((Number(t) || 0) * 1000), h = Math.floor(ms / 3600000), m = Math.floor((ms % 3600000) / 60000), s = Math.floor((ms % 60000) / 1000), r = ms % 1000
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')},${String(r).padStart(3, '0')}`
}
function renderSegments(segments) {
  return segments.map((s, i) => `[${s.id || 's' + String(i + 1).padStart(4, '0')}] ${fmtTime(s.start)}–${fmtTime(s.end)} | ${s.text}`).join('\n')
}
function srtOf(segments) {
  return segments.map((s, i) => `${i + 1}\n${srtTime(s.start)} --> ${srtTime(s.end)}\n${s.text}\n`).join('\n')
}
function textResult() {
  return { schema: { type: 'object', additionalProperties: true }, render: (_args, v) => [{ type: 'text', text: v.text || JSON.stringify(v) }] }
}
const OUTPUT = { type: 'object', additionalProperties: true, properties: { text: { type: 'string' } }, required: ['text'] }

export function apply(ctx) {
  const disposers = []
  const transcribeTool = {
    name: 'video_asr_transcribe',
    description: '把本地视频/音频或链接（优先抖音、哔哩哔哩；也接受完整视频URL或B站BV号）下载并转成带时间戳的原始文字。仅当此工具被调用时才启动一次性 FunASR 进程；成功后返回 jobId、原稿路径和句子预览。之后请主动阅读并在必要时用 video_asr_apply_corrections 复核修订。',
    parameters: {
      type: 'object', additionalProperties: false, required: ['target'],
      properties: {
        target: { type: 'string', description: '本地视频绝对路径，或抖音/哔哩哔哩链接（也可以直接给BV号）。' },
        hotwords: { type: 'string', description: '可选：空格分隔的专有名词/热词，给 FunASR 提高识别率。' },
      },
    },
    output: textResult(),
    async execute(args) {
      if (!args || typeof args.target !== 'string' || !args.target.trim()) throw new Error('target 必填：本地视频绝对路径或抖音/B站链接')
      mkdirSync(OUTPUT_ROOT, { recursive: true })
      const jobId = new Date().toISOString().replace(/[-:.TZ]/g, '').slice(0, 14) + '-' + randomBytes(3).toString('hex')
      const dir = jobDir(jobId)
      mkdirSync(dir, { recursive: true })
      const { result } = await runWorker(['--target', args.target, '--job', dir, '--job-id', jobId, '--hotwords', args.hotwords || ''])
      const raw = JSON.parse(readFileSync(result.files.raw_json, 'utf8'))
      try { writeFileSync(join(dir, 'worker.log'), '', 'utf8') } catch {}
      const lines = renderSegments(raw.segments)
      const preview = lines.length <= 16000 ? lines : lines.slice(0, 16000) + '\n…（过长的原稿已截断，请用 video_asr_read 分段读全）'
      const text = [
        `ASR 原稿完成（待 Agent 复核）`,
        `jobId: ${jobId}`,
        `标题: ${raw.source?.title || '(未知)'}　来源: ${raw.source?.webpage_url || raw.source?.local_path || result.title}`,
        `时长: ${raw.duration}s　句子: ${raw.segments.length}　耗时: ${raw.elapsed_seconds}s　引擎: ${raw.engine}`,
        `文件: ${join(dir, 'raw.srt')} / ${join(dir, 'raw.json')}`,
        `复核状态: pending（读完原稿后调用 video_asr_apply_corrections；无需改动也传空 corrections 和 notes 标记已复核）`,
        '--- 原始逐句稿（保留原ASR，不改时间戳）---', preview,
      ].join('\n')
      return { text, jobId, status: 'pending', title: raw.source?.title || '', duration: raw.duration, segmentCount: raw.segments.length }
    },
  }

  const readTool = {
    name: 'video_asr_read',
    description: '分段读取视频转写任务的文字。默认读复核后的版本；reviewed=false 时可读未改原文。用 start 指定从第几句开始。',
    parameters: {
      type: 'object', additionalProperties: false, required: ['jobId'],
      properties: {
        jobId: { type: 'string', description: 'video_asr_transcribe 返回的 jobId。' },
        reviewed: { type: 'boolean', description: '默认 true：有复核稿读复核稿，否则读原稿；false 强制读原稿。' },
        start: { type: 'integer', description: '起始句序号，1 开始，默认 1。' },
      },
    },
    output: textResult(),
    async execute(args) {
      if (!args || typeof args.jobId !== 'string') throw new Error('jobId 必填')
      const j = loadJob(args.jobId)
      const useCorrected = args.reviewed !== false && j.corrected
      const doc = useCorrected ? j.corrected : j.raw
      const start = Math.max(1, Number.isInteger(args.start) ? args.start : 1)
      let text = ''; const lines = []
      for (let i = start - 1; i < doc.segments.length; i++) {
        const s = doc.segments[i]; const line = `[${s.id || 's' + String(i + 1).padStart(4, '0')}] ${fmtTime(s.start)}–${fmtTime(s.end)} | ${s.text}`
        if (text.length + line.length > 18000) break
        lines.push(line); text += line + '\n'
      }
      const last = start + lines.length - 1
      const more = last < doc.segments.length ? `\n…还有 ${doc.segments.length - last} 句，继续用 start=${last + 1}` : ''
      const status = j.review?.status === 'reviewed' ? 'reviewed' : 'pending'
      return { text: `jobId ${args.jobId} · ${useCorrected ? '复核稿' : 'ASR原稿'}（${status}）· 第 ${start}–${last} / ${doc.segments.length} 句\n${text}${more}\n原文文件: ${join(j.dir, 'raw.json')}\n复核后文件: ${j.corrected ? join(j.dir, 'corrected.json') : '(尚未生成)'}`, jobId: args.jobId, status }
    },
  }

  const correctTool = {
    name: 'video_asr_apply_corrections',
    description: 'Agent 读完原稿后，按句子 id 提交纠错（同音字、名称、断句），插件逐条校验并写出 corrected.json/.srt/.txt 与修订历史。不编造新句、不改时间戳；无错也需要传空 corrections 并写 notes 以标记复核完成。',
    parameters: {
      type: 'object', additionalProperties: false, required: ['jobId'],
      properties: {
        jobId: { type: 'string', description: '转写任务 id。' },
        corrections: { type: 'array', description: '纠错列表；每条必须指向已有句子 id。', items: { type: 'object', additionalProperties: false, required: ['id', 'text'], properties: { id: { type: 'string', description: '原稿中的句子 id，如 s0003' }, text: { type: 'string', description: '订正后的完整句子文本' }, reason: { type: 'string', description: '简短理由（同音字、专名、上下文）' } } } },
        notes: { type: 'string', description: '本轮主动复核的说明：你依据了什么上下文、哪些没改/为什么。' },
      },
    },
    output: textResult(),
    async execute(args) {
      if (!args || typeof args.jobId !== 'string') throw new Error('jobId 必填')
      if (!Array.isArray(args.corrections)) throw new Error('corrections 必须是数组；无需改动传 []')
      const j = loadJob(args.jobId)
      const prevNote = j.review?.notes || ''
      if (args.corrections.length === 0 && !(typeof args.notes === 'string' && args.notes.trim())) throw new Error('corrections 为空时 notes 必须说明复核依据（避免未复核被标成已复核）')
      const doc = j.corrected ? JSON.parse(JSON.stringify(j.corrected)) : JSON.parse(JSON.stringify(j.raw))
      const history = j.review?.history ? JSON.parse(JSON.stringify(j.review.history)) : []
      const seen = new Set(); const changes = []
      for (const c of args.corrections) {
        if (!c || typeof c.id !== 'string' || typeof c.text !== 'string' || !c.text.trim()) throw new Error('corrections 每项需 {id,text}，text 不能为空')
        if (seen.has(c.id)) throw new Error('同一次提交里句子 id 重复: ' + c.id)
        seen.add(c.id)
        const seg = doc.segments.find(s => s.id === c.id)
        if (!seg) throw new Error('未知句子 id: ' + c.id)
        const before = seg.text, after = c.text.trim()
        changes.push({ id: seg.id, start: seg.start, end: seg.end, before, after, reason: typeof c.reason === 'string' ? c.reason.trim() : '' })
        seg.text = after
      }
      doc.text = doc.segments.map(s => s.text).join('')
      doc.review_status = 'reviewed'
      const at = new Date().toISOString()
      history.push({ at, notes: typeof args.notes === 'string' ? args.notes.trim() : '', changes })
      const review = { schema_version: 1, jobId: args.jobId, status: 'reviewed', reviewed_at: at, notes: typeof args.notes === 'string' ? args.notes.trim() : prevNote, total_changed: history.reduce((n, h) => n + h.changes.length, 0), history }
      writeFileSync(join(j.dir, 'corrected.json'), JSON.stringify(doc, null, 2), 'utf8')
      writeFileSync(join(j.dir, 'corrected.txt'), doc.segments.map(s => s.text).join('\n') + '\n', 'utf8')
      writeFileSync(join(j.dir, 'corrected.srt'), srtOf(doc.segments), 'utf8')
      writeFileSync(join(j.dir, 'review.json'), JSON.stringify(review, null, 2), 'utf8')
      const diffLines = changes.length ? changes.map(c => `[${c.id}] ${fmtTime(c.start)}\n  原: ${c.before}\n  改: ${c.after}\n  因: ${c.reason || '(未填)'}`).join('\n') : '（无文字改动，仅标记已复核）'
      return { text: `复核已保存 · jobId ${args.jobId} · 本次改 ${changes.length} 句 · 累计 ${review.total_changed} 句\n${diffLines}\n说明: ${review.notes || '(未填)'}\n文件: ${join(j.dir, 'corrected.srt')} / ${join(j.dir, 'corrected.json')} / ${join(j.dir, 'review.json')}`, jobId: args.jobId, changed: changes.length, status: 'reviewed', files: { srt: join(j.dir, 'corrected.srt'), json: join(j.dir, 'corrected.json'), review: join(j.dir, 'review.json') } }
    },
  }

  disposers.push(ctx.tools.register(transcribeTool), ctx.tools.register(readTool), ctx.tools.register(correctTool))
  return () => {
    for (const t of timers) clearTimeout(t)
    timers.clear()
    for (const c of active) { try { c.kill() } catch {} }
    active.clear()
    for (const d of disposers.reverse()) { try { d?.() } catch {} }
  }
}
