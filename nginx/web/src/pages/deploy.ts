import '../styles/deploy.css';

const apiBase = `${window.location.protocol}//${window.location.hostname}:8085`;

interface BranchesPayload {
  configured?: boolean;
  branches?: string[];
  current_branch?: string;
  current_sha?: string;
  error?: string;
}

function byId<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing required element #${id}`);
  return el as T;
}

const bannerEl = byId<HTMLElement>('status-banner');
const branchListEl = byId<HTMLElement>('branch-list');
const currentBranchEl = byId<HTMLElement>('current-branch');
const currentShaEl = byId<HTMLElement>('current-sha');
const refreshBtn = byId<HTMLButtonElement>('refresh-btn');
const deployProgressEl = byId<HTMLElement>('deploy-progress');

let currentBranch = '';
// True while a deploy (and its post-restart verification) is in flight. Locks the UI.
let active = false;

function setBanner(msg: string, kind: string): void {
  bannerEl.textContent = msg;
  bannerEl.className = 'status-banner' + (kind ? ` ${kind}` : '');
}

function clearBanner(): void {
  bannerEl.textContent = '';
  bannerEl.className = 'status-banner';
}

function setActive(value: boolean): void {
  active = value;
  refreshBtn.disabled = value;
  for (const btn of branchListEl.querySelectorAll<HTMLButtonElement>('.deploy-btn')) {
    btn.disabled = value || btn.dataset.branch === currentBranch;
  }
}

function showProgress(msg: string, kind: string): void {
  deployProgressEl.textContent = msg;
  deployProgressEl.className = 'deploy-progress ' + kind;
}

function renderBranches(data: BranchesPayload): void {
  currentBranch = data.current_branch || '';
  const sha = data.current_sha || '';

  currentBranchEl.replaceChildren();
  if (currentBranch) {
    const name = document.createElement('span');
    name.textContent = currentBranch;
    currentBranchEl.appendChild(name);
    const badge = document.createElement('span');
    badge.className = 'now-badge';
    badge.textContent = 'Currently Deployed';
    currentBranchEl.appendChild(badge);
  } else {
    currentBranchEl.textContent = 'Unknown';
  }
  currentShaEl.textContent = sha ? `HEAD at ${sha}` : '';

  branchListEl.replaceChildren();
  const branches = data.branches;

  if (branches === undefined) {
    setBanner(data.error || 'Could not load branches.', 'err');
    const note = document.createElement('p');
    note.className = 'empty-note';
    note.textContent = 'Branches are unavailable.';
    branchListEl.appendChild(note);
    return;
  }

  if (branches.length === 0) {
    const note = document.createElement('p');
    note.className = 'empty-note';
    note.textContent = 'No branches found.';
    branchListEl.appendChild(note);
    return;
  }

  for (const branch of branches) {
    const card = document.createElement('div');
    card.className = 'branch-card' + (branch === currentBranch ? ' current' : '');

    const name = document.createElement('div');
    name.className = 'branch-name';
    name.textContent = branch;

    const deployBtn = document.createElement('button');
    deployBtn.type = 'button';
    deployBtn.className = 'deploy-btn';
    deployBtn.dataset.branch = branch;
    deployBtn.textContent = branch === currentBranch ? 'Deployed' : 'Deploy';
    deployBtn.disabled = active || branch === currentBranch;
    if (branch !== currentBranch) {
      deployBtn.addEventListener('click', () => {
        void deployBranch(branch);
      });
    }

    card.appendChild(name);
    card.appendChild(deployBtn);
    branchListEl.appendChild(card);
  }
}

async function loadBranches(): Promise<void> {
  if (active) return;
  refreshBtn.disabled = true;
  try {
    const res = await fetch(`${apiBase}/api/branches`, { cache: 'no-store' });
    const data = (await res.json().catch(() => ({}))) as BranchesPayload;
    if (!res.ok) {
      setBanner(data.error || `Failed to load branches (${res.status}).`, 'err');
      branchListEl.replaceChildren();
      return;
    }
    clearBanner();
    if (data.configured === false) {
      setBanner(
        'Deploy is not configured on this server. See AGENT.md for host setup.', 'warn',
      );
    }
    renderBranches(data);
  } catch {
    setBanner('Could not reach the deploy API on port 8085.', 'err');
    branchListEl.replaceChildren();
    const note = document.createElement('p');
    note.className = 'empty-note';
    note.textContent = 'Deploy API unreachable.';
    branchListEl.appendChild(note);
  } finally {
    if (!active) refreshBtn.disabled = false;
  }
}

async function deployBranch(branch: string): Promise<void> {
  if (active || branch === currentBranch) return;
  const ok = window.confirm(
    `Deploy "${branch}"?\n\nThis checks out the branch on the host and restarts the nginx stack.`,
  );
  if (!ok) return;

  setActive(true);
  showProgress(`Deploying ${branch}...`, 'running');
  setBanner(`Deploying ${branch}; the server is restarting.`, 'warn');

  try {
    const res = await fetch(`${apiBase}/api/deploy`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ branch }),
    });
    if (!res.ok) {
      const body = (await res.json().catch(() => ({}))) as { error?: string };
      showProgress(body.error || `Deploy failed (${res.status}).`, 'err');
      setBanner(body.error || 'Deploy failed.', 'err');
      setActive(false);
      return;
    }
    void verifyAfterDeploy(branch, 0);
  } catch {
    showProgress('Could not reach the deploy API on port 8085.', 'err');
    setBanner('Could not reach the deploy API on port 8085.', 'err');
    setActive(false);
  }
}

async function verifyAfterDeploy(branch: string, attempt: number): Promise<void> {
  // The log-api container restarts itself during a deploy, so brief blips are normal.
  await new Promise((r) => setTimeout(r, 2000));

  if (attempt >= 40) {
    showProgress(`Deploy of ${branch} was started, but the server did not confirm.`, 'done');
    setBanner(`Deploy of ${branch} started; refresh to confirm.`, 'warn');
    setActive(false);
    return;
  }

  try {
    const res = await fetch(`${apiBase}/api/branches`, { cache: 'no-store' });
    const data = (await res.json().catch(() => ({}))) as BranchesPayload;
    if (data.current_branch && data.current_branch === branch) {
      renderBranches(data);
      setActive(false);
      showProgress(`Deployed ${branch}.`, 'done');
      setBanner(`Successfully deployed ${branch}.`, 'ok');
      return;
    }
  } catch {
    // Still restarting; keep polling.
  }
  void verifyAfterDeploy(branch, attempt + 1);
}

refreshBtn.addEventListener('click', () => {
  void loadBranches();
});

void loadBranches();