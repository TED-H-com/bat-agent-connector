// Where a configured host's connection comes from: entered by hand, shared on this
// computer, or copied or followed from a BAT profile. Shown only when the central announces
// profile_follow_contract_version 1; older centrals show nothing new.
export const PROFILE_FOLLOW_VERSION = 1;
export const PROFILE_SOURCE_STATES = Object.freeze(['DATA_DIRECTORY_UNAVAILABLE', 'DATA_DIRECTORY_INVALID',
  'DATA_DIRECTORY_UNREADABLE', 'PROFILE_INDEX_UNAVAILABLE', 'PROFILE_INDEX_INVALID', 'PROFILE_MISSING',
  'PROFILE_ROUTE_UNSUPPORTED', 'PROFILE_DRIFT']);

export const followsProfiles = state => state?.profile_follow_contract_version === PROFILE_FOLLOW_VERSION;

// One line for a host row, or null. A state names what is wrong with the profile; the
// consequence depends on whether the host follows it (no connection) or copied it (keeps
// the copied values).
export function hostSourceLine(source, version, acceptedUrl) {
  if (version !== PROFILE_FOLLOW_VERSION || !source) return null;
  if (source.kind === 'manual' && source.url) {
    return {key: 'setup_source_local', state: '', follow: true, url: source.url, consequence: null};
  }
  if (source.kind !== 'bat_profile') return null;
  const name = [source.profile_name, source.profile_id].find(value => typeof value === 'string' && value.trim());
  if (!name) return null;
  const follow = source.follow === true;
  const state = typeof source.state === 'string' ? source.state : '';
  if (follow && state === 'PROFILE_DRIFT') return {key: 'setup_source_new_certificate', name, state, follow, consequence: null};
  if (follow && !state && source.url && acceptedUrl) {
    try {
      if (new URL(source.url).href !== new URL(acceptedUrl).href) {
        return {key: 'setup_source_moved', name, state, follow, url: source.url, consequence: null};
      }
    } catch { /* Keep the ordinary source line for incomplete rows. */ }
  }
  if (!state) return {key: follow ? 'setup_source_following' : 'setup_source_copied', name, state, follow, consequence: null};
  return {key: PROFILE_SOURCE_STATES.includes(state) ? `setup_source_state_${state}` : 'setup_source_state_unknown',
    name, state, follow, consequence: follow ? 'setup_source_consequence_following' : 'setup_source_consequence_copied'};
}

export function hostSourceText(line, t) {
  if (!line) return '';
  const first = t(line.key, {name: line.name, url: line.url});
  if (!line.consequence) return first;
  // Sentences after a full-width stop follow without a space.
  return `${first}${first.endsWith('。') ? '' : ' '}${t(line.consequence)}`;
}

const sameFor = (codes, text) => Object.fromEntries(codes.map(code => [code, text]));
const directories = ['DATA_DIRECTORY_UNAVAILABLE', 'DATA_DIRECTORY_INVALID', 'DATA_DIRECTORY_UNREADABLE'];
const indexes = ['PROFILE_INDEX_UNAVAILABLE', 'PROFILE_INDEX_INVALID'];
const prefixed = (prefix, entries) => Object.fromEntries(Object.entries(entries).map(([code, text]) => [prefix + code, text]));

const en = {
  state: {PROFILE_DRIFT: 'The BAT connection profile "{name}" now has a different address or certificate.',
    PROFILE_MISSING: 'The BAT connection profile "{name}" is no longer available or is incomplete.',
    PROFILE_ROUTE_UNSUPPORTED: 'The BAT connection profile "{name}" uses an SSH route, which cannot be followed yet.',
    ...sameFor(directories, 'The BAT application\'s data folder cannot be read, so the profile "{name}" cannot be checked.'),
    ...sameFor(indexes, 'The BAT application\'s profile list cannot be read, so the profile "{name}" cannot be checked.')},
  reason: {PROFILE_DRIFT: 'Not connecting because the BAT profile has a different certificate.',
    PROFILE_MISSING: 'Not connecting: the BAT connection profile is no longer available or is incomplete.',
    PROFILE_ROUTE_UNSUPPORTED: 'Not connecting: the BAT connection profile uses an SSH route, which cannot be followed yet.',
    ...sameFor(directories, 'Not connecting: the BAT application\'s data folder cannot be read.'),
    ...sameFor(indexes, 'Not connecting: the BAT application\'s profile list cannot be read.')},
  refusal: {PROFILE_DRIFT: 'The BAT profile has a different certificate. Use a new host name to connect.',
    PROFILE_MISSING: 'The BAT connection profile is no longer available or is incomplete, so the host cannot follow it.',
    PROFILE_ROUTE_UNSUPPORTED: 'The BAT connection profile uses an SSH route, which cannot be followed yet.',
    ...sameFor(directories, 'The BAT application\'s data folder cannot be read, so the profile cannot be checked.'),
    ...sameFor(indexes, 'The BAT application\'s profile list cannot be read, so the profile cannot be checked.')},
  other: {setup_source_following: 'Follows the BAT connection profile "{name}".',
    setup_source_local: 'Connects to BAT on this computer at {url}.',
    setup_source_moved: 'Follows the BAT connection profile "{name}" and connects to {url}.',
    setup_source_new_certificate: 'The server in the BAT profile "{name}" has a new certificate. This host stays unchanged and keeps its history. To connect with the new certificate, create a new host from this profile.',
    setup_source_create_host: 'Create a new host from this profile',
    setup_source_copied: 'Made from the BAT connection profile "{name}"; its address and certificate were copied.',
    setup_source_state_unknown: 'The BAT connection profile "{name}" cannot be checked.',
    setup_source_consequence_following: 'This host does not connect until the profile matches again or you import it again.',
    setup_source_consequence_copied: 'This host keeps the copied address and certificate.',
    setup_follow_profile: 'Follow the BAT connection profile',
    setup_follow_profile_hint: 'Use the current address in the profile while the certificate matches.',
    setup_follow_profile_route: 'This profile reaches BAT through an SSH route, which cannot be followed yet.',
    setup_follow_on: 'Following', setup_follow_off: 'Not following'},
};

const zh = {
  state: {PROFILE_DRIFT: 'BAT 連線設定檔「{name}」的位址或憑證指紋已變更。',
    PROFILE_MISSING: 'BAT 連線設定檔「{name}」已不存在或資料不完整。',
    PROFILE_ROUTE_UNSUPPORTED: 'BAT 連線設定檔「{name}」使用 SSH 路由，目前還無法跟隨。',
    ...sameFor(directories, '無法讀取 BAT 應用程式的資料資料夾，因此無法檢查設定檔「{name}」。'),
    ...sameFor(indexes, '無法讀取 BAT 應用程式的設定檔清單，因此無法檢查設定檔「{name}」。')},
  reason: {PROFILE_DRIFT: '未連線，因為 BAT 連線設定檔的憑證指紋已變更。',
    PROFILE_MISSING: '未連線：BAT 連線設定檔已不存在或資料不完整。',
    PROFILE_ROUTE_UNSUPPORTED: '未連線：BAT 連線設定檔使用 SSH 路由，目前還無法跟隨。',
    ...sameFor(directories, '未連線：無法讀取 BAT 應用程式的資料資料夾。'),
    ...sameFor(indexes, '未連線：無法讀取 BAT 應用程式的設定檔清單。')},
  refusal: {PROFILE_DRIFT: 'BAT 連線設定檔的憑證指紋已變更。請使用新的主機名稱連線。',
    PROFILE_MISSING: 'BAT 連線設定檔已不存在或資料不完整，因此無法跟隨。',
    PROFILE_ROUTE_UNSUPPORTED: 'BAT 連線設定檔使用 SSH 路由，目前還無法跟隨。',
    ...sameFor(directories, '無法讀取 BAT 應用程式的資料資料夾，因此無法檢查設定檔。'),
    ...sameFor(indexes, '無法讀取 BAT 應用程式的設定檔清單，因此無法檢查設定檔。')},
  other: {setup_source_following: '跟隨 BAT 連線設定檔「{name}」。',
    setup_source_local: '透過 {url} 連線到這台電腦上的 BAT。',
    setup_source_moved: '跟隨 BAT 連線設定檔「{name}」，連線至 {url}。',
    setup_source_new_certificate: 'BAT 連線設定檔「{name}」的伺服器已更換憑證。這台主機會維持原設定並保留歷程。若要用新憑證連線，請從此設定檔建立新主機。',
    setup_source_create_host: '從此設定檔建立新主機',
    setup_source_copied: '由 BAT 連線設定檔「{name}」建立，已複製其位址與憑證指紋。',
    setup_source_state_unknown: '無法檢查 BAT 連線設定檔「{name}」。',
    setup_source_consequence_following: '在設定檔恢復一致或重新匯入之前，這台主機不會連線。',
    setup_source_consequence_copied: '這台主機保留已複製的位址與憑證指紋。',
    setup_follow_profile: '跟隨 BAT 連線設定檔',
    setup_follow_profile_hint: '憑證指紋相符時，使用設定檔目前的位址連線。',
    setup_follow_profile_route: '這個設定檔經由 SSH 路由連到 BAT，目前還無法跟隨。',
    setup_follow_on: '跟隨', setup_follow_off: '不跟隨'},
};

const strings = copy => ({...prefixed('setup_source_state_', copy.state), ...prefixed('setup_observation_reason_', copy.reason),
  ...prefixed('error_code_', copy.refusal), ...copy.other});
export const hostSourceStrings = {en: strings(en), 'zh-TW': strings(zh)};
