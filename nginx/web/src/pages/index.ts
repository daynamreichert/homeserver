import '../styles/index.css';

interface Service {
  name: string;
  description: string;
  url: string;
  displayUrl: string;
  icon: string;
  logIcon?: boolean;
  external?: boolean;
}

const ARROW_ICON = `
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <line x1="5" y1="12" x2="19" y2="12"></line>
    <polyline points="12 5 19 12 12 19"></polyline>
  </svg>`;

const SERVICES: Service[] = [
  {
    name: 'Pi-hole',
    description: 'Network-wide ad blocking & DNS management console',
    url: 'http://192.168.1.254:1080/admin',
    displayUrl: 'http://192.168.1.254:1080/admin',
    external: true,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
      <path d="M9 12l2 2 4-4"/>
    </svg>`,
  },
  {
    name: 'Radarr',
    description: 'Movie collection manager',
    url: 'http://192.168.1.254:7878',
    displayUrl: 'http://192.168.1.254:7878',
    external: true,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 14C13.1046 14 14 13.1046 14 12C14 10.8954 13.1046 10 12 10C10.8954 10 10 10.8954 10 12C10 13.1046 10.8954 14 12 14Z"/>
      <path d="M20 18C21.26 16.33 22 14.25 22 12C22 9.75 21.26 7.67 20 6"/>
      <path d="M4 6C2.74 7.67 2 9.75 2 12C2 14.25 2.74 16.33 4 18"/>
      <path d="M16.8 15.6C17.55 14.6 18 13.35 18 12C18 10.65 17.55 9.4 16.8 8.4"/>
      <path d="M7.2 8.4C6.45 9.4 6 10.65 6 12C6 13.35 6.45 14.6 7.2 15.6"/>
    </svg>`,
  },
  {
    name: 'Prowlarr',
    description: 'Indexer manager for torrents & usenet',
    url: 'http://192.168.1.254:9696',
    displayUrl: 'http://192.168.1.254:9696',
    external: true,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M15.7955 15.8111L21 21M18 10.5C18 14.6421 14.6421 18 10.5 18C6.35786 18 3 14.6421 3 10.5C3 6.35786 6.35786 3 10.5 3C14.6421 3 18 6.35786 18 10.5Z"/>
    </svg>`,
  },
  {
    name: 'Plex',
    description: 'Media streaming server',
    url: 'http://192.168.1.254:32400/web',
    displayUrl: 'http://192.168.1.254:32400/web',
    external: true,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M15 12.3301L9 16.6603L9 8L15 12.3301Z"/>
    </svg>`,
  },
  {
    name: 'Deluge',
    description: 'BitTorrent client with VPN',
    url: 'http://192.168.1.254:8112',
    displayUrl: 'http://192.168.1.254:8112',
    external: true,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 3V16M12 16L16 11.625M12 16L8 11.625"/>
      <path d="M15 21H9C6.17157 21 4.75736 21 3.87868 20.1213C3 19.2426 3 17.8284 3 15M21 15C21 17.8284 21 19.2426 20.1213 20.1213C19.8215 20.4211 19.4594 20.6186 19 20.7487"/>
    </svg>`,
  },
  {
    name: 'Imich',
    description: 'Photo storage & management',
    url: 'http://192.168.1.254:2283/photos',
    displayUrl: 'http://192.168.1.254:2283/photos',
    external: true,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path opacity="0.1" d="M17.1813 16.3254L15.3771 14.5213C16.5036 13.5082 17.379 12.9869 18.2001 12.8846C19.0101 12.7837 19.8249 13.0848 20.8482 13.8687C20.8935 13.9034 20.947 13.9202 21 13.9202V15.024C21 19.9452 19.9452 21 15.024 21H8.976C4.05476 21 3 19.9452 3 15.024V13.7522C3.06398 13.7522 3.12796 13.7278 3.17678 13.679L4.45336 12.4024C5.31928 11.5365 6.04969 10.8993 6.71002 10.4791C7.3679 10.0605 7.94297 9.86572 8.50225 9.86572C9.06154 9.86572 9.6366 10.0605 10.2945 10.4791C10.9548 10.8993 11.6852 11.5365 12.5511 12.4024L16.8277 16.679C16.9254 16.7766 17.0836 16.7766 17.1813 16.679C17.2789 16.5813 17.2789 16.423 17.1813 16.3254Z" fill="#323232"/>
      <path d="M3 8.976C3 4.05476 4.05476 3 8.976 3H15.024C19.9452 3 21 4.05476 21 8.976V15.024C21 19.9452 19.9452 21 15.024 21H8.976C4.05476 21 3 19.9452 3 15.024V8.976Z"/>
      <path d="M17.0045 16.5022L12.7279 12.2256C9.24808 8.74578 7.75642 8.74578 4.27658 12.2256L3 13.5022"/>
      <path d="M21.0002 13.6702C18.907 12.0667 17.478 12.2919 15.1982 14.3459"/>
      <path d="M17 8C17 8.55228 16.5523 9 16 9C15.4477 9 15 8.55228 15 8C15 7.44772 15.4477 7 16 7C16.5523 7 17 7.44772 17 8Z"/>
    </svg>`,
  },
  {
    name: 'Server Log',
    description: 'Homelab activity & maintenance notes',
    url: 'log.html',
    displayUrl: '/log.html',
    logIcon: true,
    external: false,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
      <polyline points="14 2 14 8 20 8"/>
      <line x1="16" y1="13" x2="8" y2="13"/>
      <line x1="16" y1="17" x2="8" y2="17"/>
      <polyline points="10 9 9 9 8 9"/>
    </svg>`,
  },
  {
    name: 'Deploy',
    description: 'Deploy a git branch to the mine server',
    url: 'deploy.html',
    displayUrl: '/deploy.html',
    logIcon: true,
    external: false,
    icon: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="6" cy="6" r="3"/>
      <circle cx="6" cy="18" r="3"/>
      <path d="M6 9v6"/>
      <path d="M6 6h5a3 3 0 0 1 3 3v6"/>
      <circle cx="18" cy="18" r="3"/>
      <circle cx="18" cy="6" r="3"/>
    </svg>`,
  },
];

function renderServices(services: Service[]): void {
  const grid = document.getElementById('services-grid');
  if (!grid) return;

  const fragment = document.createDocumentFragment();
  for (const service of services) {
    const card = document.createElement('a');
    card.className = 'service-card';
    card.href = service.url;
    if (service.external) {
      card.target = '_blank';
      card.rel = 'noopener noreferrer';
    }

    const left = document.createElement('div');
    left.className = 'card-left';

    const iconWrapper = document.createElement('div');
    iconWrapper.className = `icon-wrapper${service.logIcon ? ' log-icon' : ''}`;
    iconWrapper.innerHTML = service.icon;

    const info = document.createElement('div');
    info.className = 'card-info';

    const heading = document.createElement('h2');
    heading.textContent = service.name;
    if (service.external) {
      const badge = document.createElement('span');
      badge.className = 'badge';
      badge.textContent = 'Online';
      heading.append(' ', badge);
    }

    const description = document.createElement('p');
    description.textContent = service.description;

    const targetUrl = document.createElement('span');
    targetUrl.className = 'target-url';
    targetUrl.textContent = service.displayUrl;

    info.append(heading, description, targetUrl);
    left.append(iconWrapper, info);

    const arrow = document.createElement('div');
    arrow.className = 'arrow-icon';
    arrow.innerHTML = ARROW_ICON;

    card.append(left, arrow);
    fragment.append(card);
  }

  grid.replaceChildren(fragment);
}

renderServices(SERVICES);
