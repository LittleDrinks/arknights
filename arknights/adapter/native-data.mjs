import path from 'node:path';
import { pathToFileURL } from 'node:url';

const defaultData = new WeakMap();
const versionBounds = new WeakMap();
const installedBounds = new WeakMap();

export async function nativeVersionData(gameRoot, log) {
  const load = relative => import(pathToFileURL(path.join(gameRoot, relative)).href);
  const [dataModule, { DEFAULT_VERSION }, { gameData, setGameData }, { resetDefaultRegistry },
    { DataSource }, boundsModule] = await Promise.all([
    load('server/data.js'), load('shared/versions.js'), load('server/sim/content/support/index.js'),
    load('server/match/effectsMeta.js'), load('server/sim/simdata.js'), load('shared/plugins/officialBounds.js'),
  ]);
  const { applyContentBounds, exportOfficialBounds, forgetOfficialBounds, installOfficialBounds, officialBoundsOf } = boundsModule;
  if (!defaultData.has(dataModule)) {
    defaultData.set(dataModule, dataModule.loadData(dataModule.versionDataDir(DEFAULT_VERSION), { log }));
  }
  const getVersionData = id => id === DEFAULT_VERSION ? defaultData.get(dataModule) : dataModule.getVersionData(id, { log });

  class VersionDataSource extends DataSource {
    get bondIds() { return Object.keys(this.raw.bonds ?? {}); }
    rawBond(id) { return Object.hasOwn(this.raw.bonds ?? {}, id) ? this.raw.bonds[id] : null; }
    rawEffect(id) { return Object.hasOwn(this.raw.effects ?? {}, id) ? this.raw.effects[id] : null; }
  }

  const matchClass = Match => class VersionMatch extends Match {
    constructor(options) {
      super(options);
      this.ds = new VersionDataSource(this.data);
    }
  };

  const install = ({ data, content, bounds }) => {
    dataModule.setData(data);
    setGameData(content);
    if (bounds) installedBounds.set(installOfficialBounds(bounds), bounds);
    else forgetOfficialBounds();
    resetDefaultRegistry();
  };

  const bindVersionData = data => {
    if (!versionBounds.has(data)) versionBounds.set(data, officialBoundsOf(data));
    const bounds = versionBounds.get(data);
    const previousData = dataModule.getData({ log });
    const previousContent = gameData();
    const currentBounds = applyContentBounds(null);
    const knownBounds = installedBounds.get(currentBounds);
    if (previousData === data && previousContent === data && knownBounds === bounds) return () => {};
    const previousBounds = knownBounds ?? (currentBounds ? exportOfficialBounds(currentBounds) : null);
    install({ data, content: data, bounds });
    return () => install({ data: previousData, content: previousContent, bounds: previousBounds });
  };
  return { getVersionData, bindVersionData, matchClass };
}
