(() => {
  'use strict';
  const root = document.getElementById('brain-observatory');
  if (!root) return;
  const state = {project:'all', search:'', agreement:'all', feed:'all', agreementLimit:6, feedLimit:8, projectLimit:(root.dataset.obMode === 'projects' ? 12 : 6) / (matchMedia('(max-width:760px)').matches ? 2 : 1)};
  const content = root.querySelector('[data-ob-content]');
  const status = root.querySelector('[data-ob-status]');
  let pending = false;
  function times() {
    root.querySelectorAll('[data-ob-time]').forEach(el => {
      const date = new Date(el.dateTime);
      if (!Number.isNaN(date.valueOf())) {
        el.textContent = date.toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
        el.title = date.toLocaleString('zh-CN');
      }
    });
  }
  function pressed(selector, value, attribute) {
    root.querySelectorAll(selector).forEach(button => {
      const active = button.getAttribute(attribute) === value;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
    });
  }
  function apply() {
    let visible = 0;
    root.querySelectorAll('[data-project-card]').forEach(card => {
      const match = (state.project === 'all' || card.dataset.recent === 'true') &&
        (!state.search || card.dataset.search.toLocaleLowerCase().includes(state.search.toLocaleLowerCase()));
      visible += Number(match);
      card.hidden = !match || visible > state.projectLimit;
    });
    const count = root.querySelector('[data-project-count]');
    if (count) count.textContent = (visible > state.projectLimit ? state.projectLimit + ' / ' : '') + visible + ' 个项目';
    const projectMore = root.querySelector('[data-ob-more=project]');
    if (projectMore) projectMore.hidden = visible <= state.projectLimit;
    const empty = root.querySelector('[data-project-empty]');
    if (empty) empty.hidden = visible > 0 || !root.querySelector('[data-project-card]');
    let agreements = 0;
    root.querySelectorAll('[data-agreement-card]').forEach(card => {
      const match = state.agreement === 'all' || state.agreement === card.dataset.agreementKind;
      agreements += Number(match); card.hidden = !match || agreements > state.agreementLimit;
    });
    const agreementMore = root.querySelector('[data-ob-more=agreement]');
    if (agreementMore) agreementMore.hidden = agreements <= state.agreementLimit;
    const agreementEmpty = root.querySelector('[data-agreement-empty]');
    if (agreementEmpty) agreementEmpty.hidden = agreements > 0 || !root.querySelector('[data-agreement-card]');
    let events = 0;
    root.querySelectorAll('[data-feed-kind]').forEach(item => {
      const match = state.feed === 'all' || state.feed === item.dataset.feedKind;
      events += Number(match); item.hidden = !match || events > state.feedLimit;
    });
    const feedMore = root.querySelector('[data-ob-more=feed]');
    if (feedMore) feedMore.hidden = events <= state.feedLimit;
    const feedEmpty = root.querySelector('[data-feed-empty]');
    if (feedEmpty) feedEmpty.hidden = events > 0 || !root.querySelector('[data-feed-kind]');
    pressed('[data-project-filter]',state.project,'data-project-filter');
    pressed('[data-agreement-filter]',state.agreement,'data-agreement-filter');
    const search = root.querySelector('[data-project-search]');
    if (search && search.value !== state.search) search.value = state.search;
    const filter = root.querySelector('[data-feed-filter]');
    if (filter) filter.value = state.feed;
  }
  root.addEventListener('click', event => {
    const more = event.target.closest('[data-ob-more]');
    if (more) {state[more.dataset.obMore + 'Limit'] += 8; apply();}
    const project = event.target.closest('[data-project-filter]');
    const agreement = event.target.closest('[data-agreement-filter]');
    if (project) {state.project = project.dataset.projectFilter; apply();}
    if (agreement) {state.agreement = agreement.dataset.agreementFilter; state.agreementLimit = 6; apply();}
  });
  root.addEventListener('input', event => {
    if (event.target.matches('[data-project-search]')) {state.search = event.target.value; apply();}
  });
  root.addEventListener('change', event => {
    if (event.target.matches('[data-feed-filter]')) {state.feed = event.target.value; state.feedLimit = 8; apply();}
  });
  async function refresh(manual=false) {
    if (pending || document.hidden) return;
    if (!manual && ((content.contains(document.activeElement) && document.activeElement.matches('input,textarea,select')) || root.querySelector('details[open]') || String(window.getSelection()).length)) return;
    pending = true;
    const button = root.querySelector('[data-ob-refresh-button]');
    if (button) button.disabled = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(root.dataset.obRefresh, {credentials:'same-origin',cache:'no-store',signal:controller.signal});
      if (!response.ok || response.redirected) throw Error('refresh');
      const html = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = html.querySelector('[data-ob-content]');
      if (!incoming) throw Error('fragment');
      const active = document.activeElement;
      let focusSelector = null;
      for (const name of ['data-project-filter','data-agreement-filter','data-ob-more']) {
        if (content.contains(active) && active.hasAttribute(name)) focusSelector = '[' + name + '="' + CSS.escape(active.getAttribute(name)) + '"]';
      }
      content.replaceChildren(...incoming.childNodes);
      if (focusSelector) content.querySelector(focusSelector)?.focus({preventScroll:true});
      if (status) {status.textContent = '自动更新 · ' + new Date().toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});status.classList.remove('ob-refresh-failed');}
      apply(); times();
    } catch (_) {
      if (status) {status.textContent = '更新暂未完成 · 保留上次结果';status.classList.add('ob-refresh-failed');}
    } finally {
      clearTimeout(timeout);pending = false;
      if (button) button.disabled = false;
    }
  }
  root.querySelector('[data-ob-refresh-button]')?.addEventListener('click', () => refresh(true));
  root.addEventListener('click', event => {
    const link = event.target.closest('a[href*="#event-"]');
    if (link && link.hash) {
      const target = document.getElementById(link.hash.slice(1));
      const history = target?.closest('details');
      if (history) history.open = true;
    }
  });
  if (location.hash.startsWith('#event-')) {
    const target = document.getElementById(location.hash.slice(1));
    const history = target?.closest('details');
    if (history) {history.open = true;target.scrollIntoView();}
  }
  apply(); times();
  const timer = setInterval(() => refresh(false), 30000);
  window.addEventListener('pagehide', () => clearInterval(timer), {once:true});
})();
