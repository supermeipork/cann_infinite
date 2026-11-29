/* GitCode Notebook 浏览器端保活（贴在 DevTools Console 里跑一次即可）
 *
 * 作用（全部是本地的，不动服务端）：
 *   1. Web Worker 计时器绕开浏览器后台标签页的定时器节流；
 *   2. 每 45s 打一次 /aihub/api/v1/notebook/detail，保持登录态与实例活跃；
 *   3. 每 30s ping 一次 Jupyter 的 /api/status，保持前端 WebSocket 不被回收；
 *   4. 页面显示"已暂停/未启动"时，自动点"激活 Notebook"按钮，配合外部 supervisor 双保险；
 *   5. 断线重连：fetch 连续失败 5 次就 reload 页面（Token 过期场景除外）。
 *
 * 注意：它挡得住"空闲回收"，挡不住服务端 2 小时硬 TTL。硬 TTL 只能靠外面的
 *       supervisor + bootstrap 续接（见 ../README.md）。
 */
(() => {
  if (window.__labKeepAlive?.timer) {
    console.log('[keepalive] 已在运行，先执行 __labKeepAlive.stop() 再重贴');
    return;
  }

  const CFG = {
    detailMs: 45_000,      // 状态心跳
    jupyterMs: 30_000,     // Jupyter 心跳
    reloadAfter: 5,        // 连续失败几次 reload
    autoActivate: true,    // 自动点"激活 Notebook"
  };

  const workerSrc = `
    let t1, t2;
    onmessage = (e) => {
      if (e.data === 'start') {
        clearInterval(t1); clearInterval(t2);
        t1 = setInterval(() => postMessage('detail'), ${CFG.detailMs});
        t2 = setInterval(() => postMessage('jupyter'), ${CFG.jupyterMs});
      }
      if (e.data === 'stop') { clearInterval(t1); clearInterval(t2); }
    };
  `;
  const worker = new Worker(URL.createObjectURL(new Blob([workerSrc], { type: 'text/javascript' })));

  const state = { fails: 0, lastStatus: null, startedAt: Date.now(), beats: 0 };

  const log = (...a) => console.log('%c[keepalive]', 'color:#2e7d32', ...a);

  async function detailPing() {
    try {
      const r = await fetch('/aihub/api/v1/notebook/detail', {
        credentials: 'include',
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const js = await r.json();
      const st = js?.data?.status ?? js?.status;
      state.fails = 0;
      state.beats++;
      if (st !== state.lastStatus) {
        log('status ->', st, '(1=open 0=starting 2=closed 3=error)');
        state.lastStatus = st;
      }
      if ((st === 2 || st === -1 || st === 3) && CFG.autoActivate) tryActivate();
      return st;
    } catch (e) {
      state.fails++;
      console.warn('[keepalive] detail 失败', state.fails, e.message);
      if (state.fails >= CFG.reloadAfter) {
        log('连续失败，reload 页面');
        location.reload();
      }
    }
  }

  async function jupyterPing() {
    try {
      const u = new URL(location.href);
      const token = u.searchParams.get('token') || '';
      const base = location.pathname.replace(/\/(lab|tree|notebooks).*$/, '/');
      await fetch(`${base}api/status?token=${encodeURIComponent(token)}`, {
        credentials: 'include',
        cache: 'no-store',
      });
    } catch (e) {
      /* 忽略 */
    }
  }

  function tryActivate() {
    const texts = ['激活 Notebook', '立即启动', '启动', '重新启动'];
    const nodes = [...document.querySelectorAll('button, a, div[role=button], span')];
    for (const t of texts) {
      const el = nodes.find((n) => n.offsetParent && (n.textContent || '').trim() === t);
      if (el) {
        el.click();
        log('已点击', t);
        return true;
      }
    }
    return false;
  }

  worker.onmessage = (e) => {
    if (e.data === 'detail') detailPing();
    if (e.data === 'jupyter') jupyterPing();
  };
  worker.postMessage('start');

  window.__labKeepAlive = {
    timer: worker,
    state,
    stop() {
      worker.postMessage('stop');
      worker.terminate();
      delete window.__labKeepAlive;
      log('已停止');
    },
    status() {
      return { ...state, uptimeMin: ((Date.now() - state.startedAt) / 60000).toFixed(1) };
    },
  };

  detailPing();
  jupyterPing();
  setInterval(() => log('still alive', window.__labKeepAlive.status()), 600_000);
  log('已启动。__labKeepAlive.status() 查看状态，__labKeepAlive.stop() 停止。');
})();
