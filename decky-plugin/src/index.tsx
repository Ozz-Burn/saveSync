import React, { useEffect, useState } from "react";
import {
  ButtonItem,
  PanelSection,
  PanelSectionRow,
  ToggleField,
  DropdownItem,
  Field,
  Router,
  staticClasses
} from "@decky/ui";
import { callable, definePlugin } from "@decky/api";
import { FaCloudUploadAlt } from "react-icons/fa";

interface GameStatus {
  id: string;
  name: string;
  steam_appid?: string;
  enabled: boolean;
  status: string;
  last_sync: string;
}

interface DaemonState {
  daemon_running: boolean;
  active_collection?: string;
  games: GameStatus[];
  error?: string;
}

interface AutoAddResponse {
  ok: boolean;
  need_choice?: boolean;
  candidates?: string[];
  local_path?: string;
  error?: string;
}

const getStatus = callable<[], DaemonState>("get_status");
const getCollections = callable<[], { ok: boolean; active: string; collections: string[] }>("get_collections");
const autoAddGame = callable<[string, string, string, string], AutoAddResponse>("auto_add_game");
const syncAll = callable<[], { ok: boolean }>("sync_all");
const syncGame = callable<[string], { ok: boolean }>("sync_game");
const toggleGame = callable<[string], { ok: boolean }>("toggle_game");
const startDaemon = callable<[], { ok: boolean }>("start_daemon");

const Content: React.FC = () => {
  const [state, setState] = useState<DaemonState>({ daemon_running: false, games: [] });
  const [collections, setCollections] = useState<string[]>(["my_games"]);
  const [selectedCol, setSelectedCol] = useState<string>("my_games");
  const [candidates, setCandidates] = useState<string[]>([]);
  const [feedback, setFeedback] = useState<string>("");
  const [busy, setBusy] = useState<boolean>(false);

  const runningApp = Router.MainRunningApp;
  const runningName = runningApp?.display_name || "";
  const runningAppId = runningApp?.appid ? String(runningApp.appid) : "";

  const isRunningAlreadyAdded = Boolean(
    runningName &&
      state.games.some(
        (g) =>
          (runningAppId && g.steam_appid === runningAppId) ||
          g.name.toLowerCase() === runningName.toLowerCase()
      )
  );

  const refresh = async () => {
    const data = await getStatus();
    if (data) {
      setState(data);
      if (data.active_collection && !selectedCol) {
        setSelectedCol(data.active_collection);
      }
    }
  };

  useEffect(() => {
    refresh();
    getCollections().then((res) => {
      if (res?.ok && res.collections?.length) {
        setCollections(res.collections);
        setSelectedCol(res.active || res.collections[0]);
      }
    });
    const timer = setInterval(refresh, 3000);
    return () => clearInterval(timer);
  }, []);
  const handleAutoAdd = async (chosenPath = "") => {
    if (!runningName) return;
    setBusy(true);
    setFeedback("");
    const res = await autoAddGame(runningName, runningAppId, selectedCol, chosenPath);
    if (res?.ok) {
      setCandidates([]);
      setFeedback(`✅ Добавлено: ${res.local_path}`);
      await refresh();
    } else if (res?.need_choice && res.candidates) {
      setCandidates(res.candidates);
      setFeedback("Найдено несколько папок в префиксе — выберите нужную:");
    } else {
      setFeedback(`⚠️ ${res?.error || "Не удалось найти папку сохранений"}`);
    }
    setBusy(false);
  };

  const handleSyncAll = async () => {
    setBusy(true);
    await syncAll();
    setTimeout(async () => {
      await refresh();
      setBusy(false);
    }, 1000);
  };

  const handleStartDaemon = async () => {
    setBusy(true);
    await startDaemon();
    setTimeout(async () => {
      await refresh();
      setBusy(false);
    }, 1500);
  };

  if (!state.daemon_running) {
    return (
      <PanelSection title="Служба SaveSync">
        <PanelSectionRow>
          <Field label="Статус фонового сервиса" description="Демон не запущен или не настроен в Desktop Mode">
            Остановлен
          </Field>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={handleStartDaemon}>
            Запустить службу SaveSync
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  return (
    <>
      {runningName && !isRunningAlreadyAdded && (
        <PanelSection title="Текущая игра">
          <PanelSectionRow>
            <DropdownItem
              label="Коллекция"
              rgOptions={collections.map((c) => ({ data: c, label: c }))}
              selectedOption={selectedCol}
              onChange={(opt) => setSelectedCol(String(opt.data))}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" disabled={busy} onClick={() => handleAutoAdd("")}>
              {busy ? "Поиск сохранений..." : `➕ Добавить «${runningName}» в SaveSync`}
            </ButtonItem>
          </PanelSectionRow>
          {candidates.map((cand) => (
            <PanelSectionRow key={cand}>
              <ButtonItem layout="below" disabled={busy} onClick={() => handleAutoAdd(cand)}>
                📁 {cand.split("/").slice(-2).join("/")}
              </ButtonItem>
            </PanelSectionRow>
          ))}
          {feedback && (
            <PanelSectionRow>
              <Field description={feedback} />
            </PanelSectionRow>
          )}
        </PanelSection>
      )}

      <PanelSection title="Управление">
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={handleSyncAll}>
            {busy ? "Синхронизация..." : "Синхронизировать все игры"}
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title={`Игры (${state.games.length})`}>
        {state.games.length === 0 ? (
          <PanelSectionRow>
            <Field description="Запустите игру или добавьте её в Desktop Mode">
              Список игр пуст
            </Field>
          </PanelSectionRow>
        ) : (
          state.games.map((g) => (
            <React.Fragment key={g.id}>
              <PanelSectionRow>
                <ToggleField
                  label={g.name}
                  description={`${g.status} • ${g.last_sync}`}
                  checked={g.enabled}
                  onChange={async () => {
                    await toggleGame(g.id);
                    await refresh();
                  }}
                />
              </PanelSectionRow>
              <PanelSectionRow>
                <ButtonItem
                  layout="below"
                  disabled={!g.enabled}
                  onClick={async () => {
                    await syncGame(g.id);
                    setTimeout(refresh, 800);
                  }}
                >
                  Синхронизировать «{g.name}»
                </ButtonItem>
              </PanelSectionRow>
            </React.Fragment>
          ))
        )}
      </PanelSection>
    </>
  );
};

export default definePlugin(() => ({
  name: "SaveSync",
  titleView: <div className={staticClasses.Title}>SaveSync</div>,
  content: <Content />,
  icon: <FaCloudUploadAlt />,
  onDismount() {}
}));
