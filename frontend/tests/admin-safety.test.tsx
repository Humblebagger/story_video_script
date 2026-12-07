/** 后台「内容拦截」页：列表、按状态与时间筛选、按编号查找、放行与撤回放行（二次确认、说明在确认框里、模型拒答不可放行）、
 *  分页、同文本多用户、错误页按编号查不到时转查拦截记录并带编号跳到对应行。
 *  用桩后端代替 /admin 接口。跑法：npm test */
import { Window } from 'happy-dom'

const win = new Window({ url: 'http://localhost:5173' })
const g = globalThis as Record<string, unknown>
for (const k of ['window', 'document', 'navigator', 'location', 'HTMLElement',
                 'Element', 'Node', 'Event', 'CustomEvent', 'KeyboardEvent', 'getComputedStyle',
                 'localStorage', 'sessionStorage', 'PointerEvent', 'MouseEvent', 'matchMedia', 'ResizeObserver',
                 'DOMRect', 'MutationObserver']) {
  Object.defineProperty(g, k, {
    value: (win as unknown as Record<string, unknown>)[k], writable: true, configurable: true,
  })
}
g.IS_REACT_ACT_ENVIRONMENT = true
g.requestAnimationFrame = (cb: (t: number) => void) => setTimeout(() => cb(performance.now()), 16) as unknown as number
g.cancelAnimationFrame = (id: number) => clearTimeout(id)

const at = new Date().toISOString()
const block = (id: string, extra: Record<string, unknown>) => ({
  id, at, last_at: at, hits: 1, user_id: 'u-bob', username: 'bob', novel_id: 'n1', novel_title: '药',
  chapter_id: 'c1', chapter_title: '第一章', version_id: 'v1', clip_id: null, stage: 'convert', category: 'sexual',
  reason: '露骨描写', reason_code: null, excerpt: '摘录甲', status: 'blocked', released_by: null, released_at: null,
  releasable: true, user_count: 1, users_capped: false, last_user_id: 'u-bob', last_novel_id: 'n1', last_chapter_id: 'c1',
  ...extra })
let blocks = [
  block('BLOCK001', {}),
  block('BLOCK002', { stage: 'video', clip_id: 'E01-C02', category: 'drugs', reason: '', reason_code: 'safety.reason.blocklist',
                      excerpt: '摘录乙', hits: 3 }),
  block('BLOCK003', { category: 'unspecified', reason: '', reason_code: 'safety.reason.model_refused', excerpt: '摘录丙',
                      releasable: false }),
]
const calls: string[] = []
const mode = { errors500: false, safety503: false }
const bigRows = Array.from({ length: 120 }, (_, i) => block(`BIG${String(i).padStart(3, '0')}`, { excerpt: `大批量${i}` }))
let extraRows: ReturnType<typeof block>[] = []
g.fetch = async (url: string, init?: { method?: string }) => {
  const path = String(url).replace(/^\/api/, '')
  const method = init?.method ?? 'GET'
  calls.push(`${method} ${path}`)
  const json = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)),
                                     text: async () => JSON.stringify(data) })
  const err = (status: number, detail: unknown) => ({
    ok: false, status, text: async () => JSON.stringify({ detail }), json: async () => ({ detail }) })
  if (path.startsWith('/admin/safety/blocks') && method === 'GET') {
    if (mode.safety503) return err(503, { code: 'admin.safety.audit_failed', params: {}, message: 'x' })
    const q = new URL('http://x' + path).searchParams
    const found = [...blocks, ...extraRows].filter((b) => (!q.get('status') || b.status === q.get('status'))
      && (!q.get('ref') || b.id === q.get('ref')!.toUpperCase()))
    let offset = Number(q.get('offset') ?? 0)
    if (q.get('focus')) {
      const i = found.findIndex((b) => b.id === q.get('focus')!.toUpperCase())
      if (i >= 0) offset = Math.floor(i / 50) * 50
    }
    return json({ blocks: found.slice(offset, offset + 50), total: found.length, offset, limit: 50 })
  }
  const rel = /^\/admin\/safety\/blocks\/(\w+)\/(release|revoke)$/.exec(path)
  if (rel && method === 'POST') {
    const out = rel[2] === 'release' ? { status: 'released', released_by: 'root', released_at: at }
      : { status: 'blocked', released_by: null, released_at: null }
    blocks = blocks.map((b) => (b.id === rel[1] ? { ...b, ...out } : b))
    return json(blocks.find((b) => b.id === rel[1]))
  }
  if (path === '/admin/errors') return json({ errors: [] })
  if (path.startsWith('/admin/errors/')) {
    if (mode.errors500) return err(500, { code: 'common.internal', params: {}, message: '服务器出了点问题' })
    return err(404, { code: 'admin.error_ref.not_found', params: { ref: path.split('/').pop() }, message: '没有这个参考编号' })
  }
  throw new Error(`桩后端未实现的路径: ${method} ${path}`)
}

await import('../src/components/admin/i18n')
const { act } = await import('react')
const { createRoot } = await import('react-dom/client')
import type { ReactNode } from 'react'

const must = (cond: boolean, msg: string) => { if (!cond) throw new Error('✗ ' + msg) }
const container = win.document.createElement('div')
win.document.body.appendChild(container)
let root = createRoot(container as unknown as HTMLElement)
const settle = async (ms = 30) => { await act(async () => { await new Promise((r) => setTimeout(r, ms)) }) }
const text = () => container.textContent ?? ''
const byId = (id: string) => container.querySelector(`[data-testid="${id}"]`)
const click = async (el: unknown) => {
  await act(async () => {
    (el as EventTarget).dispatchEvent(new win.MouseEvent('click', { bubbles: true, cancelable: true }) as unknown as Event)
  })
  await settle()
}
const type = async (el: unknown, value: string) => {
  await act(async () => {
    const input = el as HTMLInputElement
    Object.getOwnPropertyDescriptor(win.HTMLInputElement.prototype, 'value')!.set!.call(input, value)
    input.dispatchEvent(new win.Event('input', { bubbles: true }) as unknown as Event)
  })
}
const submit = async (form: unknown) => {
  await act(async () => {
    (form as EventTarget).dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }) as unknown as Event)
  })
  await settle()
}
const remount = async (node: ReactNode) => {
  await act(async () => { root.unmount() })
  root = createRoot(container as unknown as HTMLElement)
  await act(async () => { root.render(node) })
  await settle()
}

const { AdminNavContext } = await import('../src/components/admin/navContext')
const { SafetyTab } = await import('../src/components/admin/SafetyTab')
const nav: string[] = []
let changed = 0
const scrolled: string[] = []
;(win.HTMLElement.prototype as unknown as { scrollIntoView: () => void }).scrollIntoView = function (this: { getAttribute(n: string): string | null }) {
  scrolled.push(this.getAttribute('data-testid') ?? '')
}
const wrap = (node: ReactNode) => (
  <AdminNavContext.Provider value={(to) => { nav.push(to) }}>{node}</AdminNavContext.Provider>)

// 1. 列表：缺省只看未放行；类别、理由、阶段、位置、次数、摘录都按文案显示
{
  await remount(wrap(<SafetyTab onChanged={() => { changed += 1 }} />))
  must(container.querySelector('h2')!.textContent === '内容拦截', '页名')
  must(calls.includes('GET /admin/safety/blocks?status=blocked'), `缺省筛未放行，实为 ${calls}`)
  const r1 = byId('safety-row-BLOCK001')!.textContent!
  must(['bob', '药', '第一章', '转换', '色情', '露骨描写', '摘录甲', 'BLOCK001'].every((s) => r1.includes(s)), `第一行，实为 ${r1}`)
  const r2 = byId('safety-row-BLOCK002')!.textContent!
  must(['出片', 'E01-C02', '毒品', '命中词表', '3'].every((s) => r2.includes(s)), `第二行，实为 ${r2}`)
  const r3 = byId('safety-row-BLOCK003')!
  must(r3.textContent!.includes('模型服务拒绝，放行无效') && !r3.querySelector('button'), '模型拒答：没有放行按钮，写明原因')
  must(!text().includes('放行后需用户重新发起'), '说明不再放在页面顶部，在放行确认框里')
  console.log('1. 列表 ✓')
}

// 2. 放行要二次确认：第一次点只出现确认与取消；取消不发请求；确认后发请求并刷新
{
  const row = () => byId('safety-row-BLOCK001')!
  const btn = (label: string) => [...row().querySelectorAll('button')].find((b) => b.textContent!.trim() === label)
  await click(btn('放行'))
  must(!!btn('确认放行') && !!btn('取消') && !calls.some((c) => c.startsWith('POST')), '第一次点不发请求')
  await click(btn('取消'))
  must(!!btn('放行') && !calls.some((c) => c.startsWith('POST')), '取消回到原状')
  await click(btn('放行'))
  const note = row().textContent!
  must(note.includes('放行对全站所有用户的同一段文本生效，撤回前一直有效') && note.includes('需用户重新发起转换或出片')
       && note.includes('转换阶段的放行还适用于该章未改动版本的出片') && !note.includes('重新合成配音'), `转换阶段的确认框说明，实为 ${note}`)
  await click(btn('确认放行'))
  must(calls.includes('POST /admin/safety/blocks/BLOCK001/release'), '确认后发放行请求')
  must(!byId('safety-row-BLOCK001'), '放行后不再出现在未放行列表里')
  must(changed === 1, `放行成功后立刻通知外框刷新未放行计数，实为 ${changed}`)
  console.log('2. 放行 ✓')
}

// 3. 筛选：切到「已放行」「全部」；按编号查找
{
  const select = byId('safety-status')!
  const released = [...select.querySelectorAll('button')].find((b) => b.getAttribute('data-value') === 'released')!
  await click(released)
  must(calls.includes('GET /admin/safety/blocks?status=released') && !!byId('safety-row-BLOCK001')
       && byId('safety-row-BLOCK001')!.textContent!.includes('已放行'), '已放行列表')
  await type(container.querySelector('input')!, 'block002')
  await submit(container.querySelector('form')!)
  must(calls.includes('GET /admin/safety/blocks?ref=block002') && !!byId('safety-row-BLOCK002')
       && !byId('safety-row-BLOCK001'), `按编号查找，实为 ${calls.slice(-2)}`)
  console.log('3. 筛选与查找 ✓')
}

// 4. 错误页：编号在错误记录里查不到时转查拦截记录，找到就给出去内容拦截页的链接
{
  const { ErrorsTab } = await import('../src/components/admin/ErrorsTab')
  await remount(wrap(<ErrorsTab />))
  await type(container.querySelector('input')!, 'BLOCK002')
  await submit(container.querySelector('form')!)
  must(calls.includes('GET /admin/errors/BLOCK002') && calls.includes('GET /admin/safety/blocks?ref=BLOCK002'), '先查错误再查拦截')
  const hit = byId('errors-safety-hit')!
  must(hit.textContent!.includes('这是内容拦截记录') && hit.querySelector('a')!.getAttribute('href') === '/admin/safety?ref=BLOCK002',
    `命中提示，实为 ${hit.textContent}`)
  await type(container.querySelector('input')!, 'NOPE0000')
  await submit(container.querySelector('form')!)
  must(!byId('errors-safety-hit') && !!container.querySelector('[role="alert"]'), '两边都没有：照旧报找不到')
  console.log('4. 错误页转查 ✓')

  // 5. 只在错误记录返回「没有这个编号」时转查；转查失败显示这次失败，不当成没有
  mode.errors500 = true
  let before = calls.length
  await type(container.querySelector('input')!, 'BLOCK002')
  await submit(container.querySelector('form')!)
  must(!calls.slice(before).some((c) => c.startsWith('GET /admin/safety/blocks')), `错误记录查询本身失败不转查，实为 ${calls.slice(before)}`)
  must(!!container.querySelector('[role="alert"]') && !byId('errors-safety-hit'), '显示错误记录查询的失败')
  mode.errors500 = false
  mode.safety503 = true
  before = calls.length
  await type(container.querySelector('input')!, 'BLOCK002')
  await submit(container.querySelector('form')!)
  must(calls.slice(before).includes('GET /admin/safety/blocks?ref=BLOCK002'), '404 才转查')
  const alert = container.querySelector('[role="alert"]')?.textContent ?? ''
  must(alert.includes('审计记录写入失败') && !alert.includes('没有这个参考编号'), `转查失败显示那次失败，实为 ${alert}`)
  mode.safety503 = false
  console.log('5. 转查失败 ✓')
}

// 6. 带编号进来（L1）：筛选切到「全部」、翻到有那一行的页、滚到那一行并高亮，不需要再输入
{
  scrolled.length = 0
  blocks = [block('BLOCK001', { status: 'released', released_by: 'root' }), ...blocks.slice(1)]
  extraRows = bigRows
  const before = calls.length
  await remount(wrap(<SafetyTab focusRef="BIG075" />))
  const got = calls.slice(before)
  must(got.length === 1 && got[0] === 'GET /admin/safety/blocks?focus=BIG075', `只取一次、带 focus，实为 ${got}`)
  const on = [...byId('safety-status')!.querySelectorAll('button')].find((b) => b.getAttribute('aria-pressed') === 'true')!
  must(on.getAttribute('data-value') === 'all', '筛选自动切到全部')
  must(byId('safety-row-BIG075')?.getAttribute('data-hit') === 'true' && !byId('safety-row-BIG000'), '高亮那一行，且落在第二页')
  must(scrolled.includes('safety-row-BIG075'), `滚到那一行，实为 ${scrolled}`)
  must(byId('safety-total')!.textContent!.includes('第 51–100 条') && byId('safety-total')!.textContent!.includes('共 123 条'), `页码与总数，实为 ${byId('safety-total')!.textContent}`)
  console.log('6. 带编号跳到对应行 ✓')
}

// 7. 分页（L8）：每页 50 条、上一页 / 下一页 / 总数；翻页不写审计（page_turn），切换筛选才写
{
  extraRows = bigRows
  await remount(wrap(<SafetyTab />))
  const pager = () => byId('safety-pager')!
  const pbtn = (label: string) => [...pager().querySelectorAll('button')].find((b) => b.textContent!.trim() === label)!
  must(pager().textContent!.includes('共 122 条') && pager().textContent!.includes('第 1–50 条'), `总数与页码，实为 ${pager().textContent}`)
  must(container.querySelectorAll('tbody tr').length === 50 && (pbtn('上一页') as unknown as { disabled: boolean }).disabled, '每页 50 条，第一页上一页不可点')
  let before = calls.length
  await click(pbtn('下一页'))
  must(calls.slice(before).join() === 'GET /admin/safety/blocks?status=blocked&offset=50&page_turn=true'
       || calls.slice(before).some((c) => c.includes('offset=50') && c.includes('page_turn=true')), `翻页带 page_turn，实为 ${calls.slice(before)}`)
  must(pager().textContent!.includes('第 51–100 条'), '第二页')
  await click(pbtn('下一页'))
  must(pager().textContent!.includes('第 101–122 条') && (pbtn('下一页') as unknown as { disabled: boolean }).disabled, '最后一页')
  before = calls.length
  await click(pbtn('上一页'))
  must(calls.slice(before).some((c) => c.includes('offset=50') && c.includes('page_turn=true')), '上一页同样不写审计')
  // 切换时间筛选：回第一页、请求带 days、不带 page_turn（写审计）
  const days = byId('safety-days')!
  before = calls.length
  await click([...days.querySelectorAll('button')].find((b) => b.getAttribute('data-value') === '7'))
  const sent = calls.slice(before)
  must(sent.length === 1 && sent[0].includes('days=7') && !sent[0].includes('page_turn') && !sent[0].includes('offset'), `切换时间筛选，实为 ${sent}`)
  must(pager().textContent!.includes('第 1–50 条'), '切换筛选回第一页')
  before = calls.length
  await click([...byId('safety-status')!.querySelectorAll('button')].find((b) => b.getAttribute('data-value') === 'all'))
  must(!calls.slice(before).some((c) => c.includes('page_turn')), '切换状态筛选写审计')
  extraRows = []
  console.log('7. 分页与时间筛选 ✓')
}

// 8. 撤回放行（L3）：已放行的记录旁有「撤回放行」，二次确认，确认框重申全站生效；成功后刷新计数并发请求
{
  blocks = [block('BLOCK001', { status: 'released', released_by: 'root' }), ...blocks.slice(1)]
  changed = 0
  await remount(wrap(<SafetyTab onChanged={() => { changed += 1 }} />))
  await click([...byId('safety-status')!.querySelectorAll('button')].find((b) => b.getAttribute('data-value') === 'released'))
  const row = () => byId('safety-row-BLOCK001')!
  const btn = (label: string) => [...row().querySelectorAll('button')].find((b) => b.textContent!.trim() === label)
  must(row().textContent!.includes('已放行（root）') && !!btn('撤回放行'), '已放行的行有撤回按钮')
  const n0 = calls.filter((c) => c.startsWith('POST')).length
  await click(btn('撤回放行'))
  must(!!btn('确认撤回') && !!btn('取消') && calls.filter((c) => c.startsWith('POST')).length === n0, '第一次点只出现确认与取消')
  must(row().textContent!.includes('已经在跑的任务不受影响') && row().textContent!.includes('对所有用户生效'), '确认框说明')
  await click(btn('取消'))
  must(!!btn('撤回放行') && calls.filter((c) => c.startsWith('POST')).length === n0, '取消不发请求')
  await click(btn('撤回放行'))
  await click(btn('确认撤回'))
  must(calls.includes('POST /admin/safety/blocks/BLOCK001/revoke') && changed === 1, `撤回请求并刷新计数，实为 ${changed}`)
  must(!byId('safety-row-BLOCK001'), '撤回后不再出现在已放行列表里')
  console.log('8. 撤回放行 ✓')
}

// 9. 配音阶段的确认框要提醒重新合成配音；同文本多用户显示最近一次与用户数；词表命中又有分类理由时两个都写
{
  blocks = [
    block('BLOCK010', { stage: 'tts', novel_title: '最近的作品', chapter_title: '最近的章', username: 'carol', user_count: 3 }),
    block('BLOCK011', { reason: '宣扬', reason_code: 'safety.reason.blocklist', user_count: 20, users_capped: true }),
  ]
  await remount(wrap(<SafetyTab />))
  const r10 = byId('safety-row-BLOCK010')!
  must(r10.textContent!.includes('carol') && r10.textContent!.includes('最近的作品 / 最近的章') && r10.textContent!.includes('共 3 位用户'),
    `最近一次与用户数，实为 ${r10.textContent}`)
  must(byId('safety-row-BLOCK011')!.textContent!.includes('共 20+ 位用户'), '满 20 个显示 20+')
  must(byId('safety-row-BLOCK011')!.textContent!.includes('命中词表：宣扬'), '命中词表与分类理由都显示')
  await click([...r10.querySelectorAll('button')].find((b) => b.textContent!.trim() === '放行'))
  must(r10.textContent!.includes('配音阶段的放行，要用户重新合成配音') && !r10.textContent!.includes('该章未改动版本的出片'), '配音阶段的说明')
  console.log('9. 配音说明、多用户、词表理由 ✓')
}

await act(async () => { root.unmount() })
console.log('\nALL PASS')
