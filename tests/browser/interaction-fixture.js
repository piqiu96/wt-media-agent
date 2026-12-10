const commentKey = document.querySelector('main').dataset.commentKey;
const surface = document.querySelector('#commentapp, .comment-container');
surface.innerHTML = `
  <form role="form" aria-label="发表评论">
    <textarea aria-label="评论内容"></textarea><button type="submit">发送</button>
  </form>
  <section role="feed" aria-setsize="1" aria-busy="false" style="min-height: 1em"></section>
  <div role="status" hidden></div>
  <div id="confirm-delete" role="dialog" aria-label="删除评论" hidden>
    <button type="button">确认删除</button>
  </div>`;
const topFeed = surface.querySelector('[role=feed]');
const status = surface.querySelector('[role=status]');
const dialog = surface.querySelector('[role=dialog]');
const fixtureWrites = [];
let nextId = 9002;
let pendingDelete;

function updateCount(feed) {
  const count = feed.children.length;
  feed.setAttribute('aria-setsize', count);
  const parentRow = feed.parentElement.closest(`[${commentKey}]`);
  if (parentRow) parentRow.dataset.replyCount = count;
}

function acknowledge(id, message) {
  status.setAttribute(commentKey, id);
  status.textContent = message;
  status.hidden = false;
}

function renderComment(id, author, uid, text, feed) {
  const row = document.createElement('article');
  row.setAttribute('role', 'article');
  row.setAttribute(commentKey, id);
  row.dataset.authorUid = uid;
  row.dataset.replyCount = '0';
  row.dataset.pinned = 'false';
  row.innerHTML = `
    <span class="comment-author"></span><div class="comment-content"></div>
    <time datetime="2026-12-08T13:20:00+08:00">13:20</time>
    <div class="comment-actions">
      <button type="button" aria-controls="reply-${id}">回复</button>
      <button type="button">置顶</button>
      <button type="button" aria-controls="confirm-delete">删除</button>
    </div>
    <form role="form" aria-label="回复评论" id="reply-${id}" hidden>
      <textarea aria-label="评论内容"></textarea><button type="submit">发送</button>
    </form>
    <section role="feed" aria-setsize="0" aria-busy="false"></section>`;
  row.querySelector('.comment-author').textContent = author;
  row.querySelector('.comment-content').textContent = text;
  const form = row.querySelector('form');
  const [reply, pin, remove] = row.querySelector('.comment-actions').children;
  reply.onclick = () => { form.hidden = false; };
  pin.onclick = () => {
    const pinned = row.dataset.pinned !== 'true';
    row.dataset.pinned = String(pinned);
    pin.textContent = pinned ? '取消置顶' : '置顶';
    fixtureWrites.push([pinned ? 'pin' : 'unpin', id]);
    if (!window.fixtureDropReceipt) acknowledge(id, pinned ? '已置顶' : '已取消置顶');
  };
  remove.onclick = () => {
    pendingDelete = row;
    dialog.setAttribute(commentKey, window.fixtureDeleteTarget || id);
    dialog.hidden = false;
  };
  form.onsubmit = event => post(event, row.querySelector('[role=feed]'), id);
  feed.append(row);
  updateCount(feed);
}

function post(event, feed, parent) {
  event.preventDefault();
  const form = event.target;
  const input = form.querySelector('textarea');
  const id = String(nextId++);
  const text = input.value;
  fixtureWrites.push(['comment', id, text, parent]);
  renderComment(id, '作者', '456', text, feed);
  input.value = '';
  if (parent) form.hidden = true;
  if (!window.fixtureDropReceipt) acknowledge(window.fixtureReceiptId || id, '已发送');
}

surface.querySelector('form').onsubmit = event => post(event, topFeed, null);
dialog.querySelector('button').onclick = () => {
  const feed = pendingDelete.parentElement;
  const id = pendingDelete.getAttribute(commentKey);
  pendingDelete.remove();
  updateCount(feed);
  fixtureWrites.push(['delete', id]);
  dialog.hidden = true;
  acknowledge(id, '已删除');
};
const like = document.querySelector('[role=toolbar] button');
if (like) like.onclick = () => {
  like.setAttribute('aria-pressed', String(like.getAttribute('aria-pressed') === 'false'));
  fixtureWrites.push(['like']);
  if (!window.fixtureDropReceipt) {
    like.insertAdjacentHTML('afterend', '<div role="status" data-aid="123">已点赞</div>');
  }
};
renderComment('9001', '观众', '789', '请问是什么游戏？', topFeed);


// A read-only fixture control linked to a single feed. The total is known before loading.
function fixturePaginate(feed, pages) {
  const parent = feed.parentElement;
  feed.id = `fixture-feed-${parent.getAttribute(commentKey) || 'top'}`;
  const total = feed.children.length + pages.flat().length;
  const updateTotal = () => {
    feed.setAttribute('aria-setsize', total);
    if (parent.hasAttribute(commentKey)) parent.dataset.replyCount = total;
  };
  updateTotal();
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = '加载更多';
  button.setAttribute('aria-controls', feed.id);
  feed.after(button);
  button.onclick = () => {
    feed.setAttribute('aria-busy', 'true');
    setTimeout(() => {
      for (const [id, uid] of pages.shift()) renderComment(id, `用户 ${uid}`, uid, '评论正文', feed);
      updateTotal();
      feed.setAttribute('aria-busy', 'false');
      if (!pages.length) button.remove();
    }, 25);
  };
  return button;
}
