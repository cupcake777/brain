(() => {
  const form = document.getElementById('literature-search');
  if (!form) return;
  const input = form.elements.query;
  const button = form.querySelector('button');
  const status = document.getElementById('literature-status');
  const results = document.getElementById('literature-results');

  function element(tag, text, className) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function renderRecord(record) {
    const article = element('article', '', 'literature-result');
    article.append(element('h2', record.title || '未命名资料'));
    const limit = 220;
    if (record.content.length > limit) {
      article.append(element('p', record.content.slice(0, limit) + '…', 'preserve'));
      const excerpt = document.createElement('details');
      excerpt.append(
        element('summary', record.truncated ? '展开摘录（节选）' : '展开摘录'),
        element('p', record.content, 'preserve'),
      );
      article.append(excerpt);
    } else {
      article.append(element('p', record.content, 'preserve'));
    }
    const source = document.createElement('details');
    source.append(element('summary', '来源'), element('code', record.citation_id));
    if (record.doi) source.append(element('p', `DOI ${record.doi}`));
    if (record.page) source.append(element('p', `第 ${record.page} 页`));
    if (record.source_url) {
      try {
        const url = new URL(record.source_url);
        if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) {
          const link = element('a', '打开来源', 'text-link');
          link.href = url.href;
          link.rel = 'noreferrer';
          const destination = document.createElement('p');
          destination.append(link);
          source.append(destination);
        }
      } catch { /* The service also validates source URLs. */ }
    }
    article.append(source);
    return article;
  }

  const errors = {
    disabled: '文献库尚未启用。',
    invalid_config: '文献库配置暂不可用。',
    dataset_not_allowed: '尚未配置可搜索的文献库。',
    quota_exceeded: '今天的查询次数已用完。',
    unauthorized: '请登录后查询。',
  };

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const query = input.value.trim();
    if (button.disabled) return;
    if (!query) {
      status.textContent = '请输入关键词。';
      return;
    }
    button.disabled = true;
    results.replaceChildren();
    status.textContent = '正在搜索…';
    try {
      const response = await fetch(form.action, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify({ query, dataset: 'literature', limit: 5 }),
      });
      const payload = await response.json();
      if (!response.ok || !['ok', 'empty'].includes(payload.status)) {
        status.textContent = errors[payload.error?.code] || '文献库暂时不可用，请稍后再试。';
        return;
      }
      if (payload.status === 'empty') {
        status.textContent = '没有找到相关摘录。';
        return;
      }
      results.replaceChildren(...payload.results.map(renderRecord));
      status.textContent = `${payload.results.length} 条摘录${payload.partial ? '，部分结果暂不可用' : ''}`;
    } catch {
      status.textContent = '文献库暂时不可用，请稍后再试。';
    } finally {
      button.disabled = false;
    }
  });
})();
