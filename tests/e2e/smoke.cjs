/* Real-browser checks against an already-running local shell, with no model network calls. */
const { createRequire } = require('node:module');
const path = require('node:path');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const requireFrontend = createRequire(path.resolve(__dirname, '../../frontend/package.json'));
const { chromium } = requireFrontend('playwright');
const output = path.resolve(__dirname, '../../artifacts/acceptance/ui');
fs.mkdirSync(output, { recursive: true });
const base = process.env.HARNESS_URL || 'http://127.0.0.1:8765';

(async () => {
  const browser = await chromium.launch({ headless: true, ...(process.platform === 'win32' ? { channel: 'msedge' } : {}) });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1100 }, acceptDownloads: true });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const baseline = await (await context.request.get(base + '/api/v1/bootstrap')).json();
  const initialDrafts = {};
  for (const [kind,id] of [['prompt','30_behavior_detect'],['workflow','default']]) {
    initialDrafts[kind] = await (await context.request.get(`${base}/api/v1/drafts/${kind}/${id}`)).json();
  }
  const failures = [], errors = [], checks = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('requestfailed', r => failures.push({ url: r.url(), error: r.failure()?.errorText }));
  async function nav(name) { await page.getByRole('navigation').getByRole('button', { name: new RegExp(name) }).click(); }
  async function screenshot(name) { await page.evaluate(() => scrollTo(0, 0)); await page.screenshot({ path: path.join(output, name + '.png'), fullPage: true }); }
  async function check(name, fn) { await fn(); checks.push({ name, passed: true }); console.log('PASS:', name); }
  try {
    await page.goto(base);
    await page.getByRole('button', { name: '高级设置', exact: true }).click();
    await page.getByRole('heading', { name: '项目与导入', exact: true }).waitFor();
    await check('create isolated mock project and inspect actual fixture', async () => {
      await page.getByLabel('项目名称', { exact: true }).fill('浏览器验收 ' + Date.now());
      await page.getByRole('button', { name: '创建项目', exact: true }).click();
      await page.getByText('项目已创建，可以导入素材或载入方案样例', { exact: true }).waitFor();
      await page.getByRole('button', { name: '载入方案样例', exact: true }).click();
      await page.getByText('JSON 结构通过', { exact: true }).waitFor();
      await page.getByText('缺少对应原视频；未验证播放、原帧映射、身份或行为。', { exact: true }).waitFor();
      await screenshot('01-project-inputs');
    });
    await check('prompt draft, publish, history, and conflict rejection', async () => {
      await nav('行为与提示词');
      const text = page.getByRole('textbox', { name: '阶段提示词正文' });
      const original = await text.inputValue();
      await text.fill(original + '\n浏览器验收说明：保持未决。');
      const promptCard = page.locator('section.card').filter({ has: page.getByRole('heading', { name: '阶段提示词', exact: true }) });
      await promptCard.getByRole('button', { name: '保存草稿', exact: true }).click();
      await page.getByText('草稿已保存到本机数据库', { exact: true }).waitFor();
      await page.reload();
      await page.getByRole('button', { name: '高级设置', exact: true }).click();
      await page.getByRole('heading', { name: '项目与导入', exact: true }).waitFor();
      await nav('行为与提示词');
      await page.waitForFunction(() => document.querySelector('[aria-label="阶段提示词正文"]')?.value.includes('浏览器验收说明'));
      await promptCard.getByRole('button', { name: '发布版本', exact: true }).click();
      await page.getByText('已发布新版本；已有任务保留原快照', { exact: true }).waitFor();
      await promptCard.getByRole('button', { name: '历史 / 恢复', exact: true }).click();
      await promptCard.getByLabel('历史版本').waitFor();
      await promptCard.getByRole('button', { name: '与当前版本比较', exact: true }).click();
      await promptCard.locator('pre.diff').filter({ hasText: '浏览器验收说明：保持未决。' }).waitFor();
      const bootstrap = await (await context.request.get(base + '/api/v1/bootstrap')).json();
      const prompt = bootstrap.prompts.find(p => p.entity_id === '30_behavior_detect');
      const conflict = await context.request.post(base + '/api/v1/prompts/30_behavior_detect/versions', { data: { expected_version: prompt.version - 1, content: prompt.content } });
      assert.equal(conflict.status(), 409);
      await screenshot('02-prompts');
    });
    await check('workflow layout persistence and backend guard', async () => {
      await nav('工作流');
      await page.getByText('高级节点编辑 · 18 个受约束节点', { exact: true }).click();
      await page.getByText('身份先行，行为随后', { exact: true }).waitFor();
      await page.getByRole('button', { name: '校验工作流', exact: true }).click();
      await page.getByText('结构校验通过；首版仅执行离线演练。', { exact: true }).waitFor();
      const bootstrap = await (await context.request.get(base + '/api/v1/bootstrap')).json();
      const invalid = structuredClone(bootstrap.workflow.content);
      invalid.edges[0].target = 'behavior_detect';
      const response = await context.request.post(base + '/api/v1/workflows/validate', { data: invalid });
      assert.equal(response.status(), 422);
      const node = page.locator('.react-flow__node').filter({ hasText: '准备证据' });
      const box = await node.boundingBox();
      assert(box);
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down(); await page.mouse.move(box.x + box.width / 2 + 35, box.y + box.height / 2 + 25, { steps: 8 }); await page.mouse.up();
      await page.getByRole('button', { name: '发布版本', exact: true }).click();
      await page.getByText('已发布新版本；已有任务保留原快照', { exact: true }).waitFor();
      await screenshot('03-workflow');
    });
    await check('worker queue, pause, resume, completion and persistence', async () => {
      await nav('运行与预算');
      await page.getByRole('button', { name: '启动离线演练', exact: true }).click();
      await page.getByRole('button', { name: '暂停新派发', exact: true }).click();
      await page.getByText('已暂停', { exact: true }).first().waitFor();
      await page.getByRole('button', { name: '继续', exact: true }).click();
      await page.getByText('演练完成 · 真实分析未决', { exact: true }).first().waitFor({ timeout: 20000 });
      await page.getByText('真实覆盖 0 秒', { exact: true }).waitFor();
      await screenshot('04-run-monitor');
      await page.reload();
      await page.getByRole('button', { name: '高级设置', exact: true }).click();
      await nav('运行与预算');
      await page.getByText('演练完成 · 真实分析未决', { exact: true }).first().waitFor();
      await page.getByRole('button', { name: '启动离线演练', exact: true }).click();
      await page.getByRole('button', { name: '取消', exact: true }).click();
      await page.getByText('已取消', { exact: true }).first().waitFor();
    });
    await check('budget pause explains frozen snapshot and cannot resume', async () => {
      await page.getByLabel('模拟预算上限（USD，仅测试预算控制）').fill('0.0001');
      await page.getByRole('button', { name: '启动离线演练', exact: true }).click();
      await page.getByText('模拟上限不足，旧任务保持未决', { exact: true }).waitFor({timeout:15000});
      assert.equal(await page.getByRole('button', { name: '继续', exact: true }).isEnabled(), false);
      await page.getByRole('button', { name: '取消', exact: true }).click();
      await page.getByText('已取消', { exact: true }).first().waitFor();
    });
    await check('honest empty results and export gate', async () => {
      await nav('结果复核');
      await page.getByText('等待真实模型分析', { exact: true }).waitFor();
      assert.equal(await page.locator('video').count(), 0);
      await screenshot('05-results');
      await nav('导出与诊断');
      await page.getByRole('button', { name: '执行导出预检', exact: true }).click();
      await page.getByText('真实身份与行为结果未生成', { exact: true }).waitFor();
      assert.equal(await page.getByRole('button', { name: '自动结果导出 · 待接入', exact: true }).isEnabled(), false);
      const configDownload = page.waitForEvent('download');
      await page.locator('.download-row').filter({ hasText: '配置快照' }).getByRole('button', { name: '下载', exact: true }).click();
      await (await configDownload).saveAs(path.join(output, 'configuration.json'));
      const diagDownload = page.waitForEvent('download');
      await page.locator('.download-row').filter({ hasText: '脱敏诊断包' }).getByRole('button', { name: '下载', exact: true }).click();
      await (await diagDownload).saveAs(path.join(output, 'diagnostics.zip'));
      await screenshot('06-export-diagnostics');
    });
    await check('narrow viewport stays within screen', async () => {
      await page.setViewportSize({ width: 390, height: 844 });
      await nav('项目与导入');
      await screenshot('07-mobile');
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 2);
      assert.equal(overflow, false);
    });
    assert.deepEqual(errors, [], 'Browser runtime errors');
    assert.deepEqual(failures, [], 'Failed browser requests');
    fs.writeFileSync(path.join(output, 'browser-report.json'), JSON.stringify({ passed: true, checks, errors, failures, real_model_tested: false, real_video_tested: false }, null, 2));
  } catch (error) {
    await screenshot('failure');
    fs.writeFileSync(path.join(output, 'browser-report.json'), JSON.stringify({ passed: false, checks, error: String(error), errors, failures }, null, 2));
    throw error;
  } finally {
    try {
      for (const [kind,id] of [['prompt','30_behavior_detect'],['workflow','default']]) {
        const original = kind === 'prompt' ? baseline.prompts.find(p => p.entity_id === id) : baseline.workflow;
        const current = (await (await context.request.get(`${base}/api/v1/versions/${kind}/${id}`)).json())[0];
        if (JSON.stringify(original.content) !== JSON.stringify(current.content)) {
          const endpoint = kind === 'prompt' ? `/prompts/${id}/versions` : '/workflows/default/versions';
          const response = await context.request.post(base + '/api/v1' + endpoint, {data:{expected_version:current.version,content:original.content}});
          assert.equal(response.status(),200,'restore published baseline');
        }
        const draft = await (await context.request.get(`${base}/api/v1/drafts/${kind}/${id}`)).json();
        if (draft) {
          const response = await context.request.post(`${base}/api/v1/drafts/${kind}/${id}`, {data:{expected_revision:draft.revision,content:initialDrafts[kind]?.content ?? original.content}});
          assert.equal(response.status(),200,'restore baseline draft');
        }
      }
    } finally { await browser.close(); }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
