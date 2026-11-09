import { createHotContext as __vite__createHotContext } from "/@vite/client";import.meta.hot = __vite__createHotContext("/src/panels/SelectedChannelPanel.tsx");import __vite__cjsImport0_react_jsxDevRuntime from "/node_modules/.vite/deps/react_jsx-dev-runtime.js?v=b9a91d44"; const Fragment = __vite__cjsImport0_react_jsxDevRuntime["Fragment"]; const jsxDEV = __vite__cjsImport0_react_jsxDevRuntime["jsxDEV"];
var _s = $RefreshSig$();
import { Download, Eye, ExternalLink, Loader2, Pencil } from "/node_modules/.vite/deps/lucide-react.js?v=b9a91d44";
import { useI18n } from "/src/i18n.tsx";
import {
  buildVodUrl,
  channelVideoDurationSec,
  channelVodSubline,
  CHANNEL_EXPAND_STEP,
  hiddenPlatformCounts,
  isMembersOnlyVideo,
  isSyntheticArchiveId,
  isYoutubePlatformLabel
} from "/src/channelUtils.ts";
import { isClipLikeFilter, isShortsVideo } from "/src/channelContentFilter.ts";
import { YOUTUBE_COLOR, platformAccentColor, platformActiveBorder, vodCheckboxStyle } from "/src/platformColors.ts";
import { platformBulkDownloadBtn } from "/src/platformStyles.ts";
import {
  cancelWarmYoutubePreviewFull,
  channelRowWarmKind,
  initialPreviewPreferHeight,
  measurePlayerHeightCap,
  startEarlyPreviewSession,
  warmTwitchVodPreview,
  warmYoutubePreview,
  warmYoutubePreviewFull
} from "/src/previewPlayerUtils.ts?t=1794241134241";
import ChannelClipThumb from "/src/components/ChannelClipThumb.tsx";
import ChannelListIndexBadge from "/src/components/ChannelListIndexBadge.tsx";
import PlatformVodIcon from "/src/components/PlatformVodIcon.tsx";
export default function SelectedChannelPanel({
  channel: ch,
  selectedChannel,
  effectiveFlags,
  effectiveKickEnabled,
  effectiveTwitchEnabled,
  effectiveYoutubeEnabled,
  setKickEnabled,
  setTwitchEnabled,
  setYoutubeEnabled,
  youtubePlatformOnly,
  channelContentFilter,
  setChannelContentFilter,
  clipRangeDays,
  setClipRangeDays,
  clipSort,
  setClipSort,
  editingSlug,
  editingSlugValue,
  setEditingSlug,
  setEditingSlugValue,
  startEditPlatformSlug,
  commitEditPlatformSlug,
  channelsLoading,
  visibleChannelVideos,
  selectedChannelVodUrls,
  setSelectedChannelVodUrls,
  toggleChannelVodSelection,
  onBulkDownloadSelected: handleBulkDownloadChannelVods,
  bulkDownloadPlatform,
  bulkDownloadPlatforms,
  canExpandChannelList,
  onExpandChannelList: handleExpandChannelList,
  selectedChannelFirstLiveEntry,
  selectedChannelLiveEntries,
  onOpenLive: openLivePreview,
  onPrefetchLive: prefetchLiveSession,
  onSelectVod: selectVod,
  onOpenExplore: openExplorePlayer,
  frameMode,
  url
}) {
  _s();
  const { t } = useI18n();
  return /* @__PURE__ */ jsxDEV("div", { className: "flex flex-col gap-2 ml-1 pl-2 border-l-2 border-zinc-700 py-1 min-w-0", children: [
    (() => {
      const platformFiltersOn = Number(effectiveKickEnabled) + Number(effectiveTwitchEnabled) + Number(effectiveYoutubeEnabled);
      const channelPlatformsOn = ["Kick", "Twitch", "YouTube"].filter((p) => {
        const s = p === "Kick" ? ch.kickSlug : p === "Twitch" ? ch.twitchSlug : ch.youtubeSlug;
        const on = p === "Kick" ? effectiveKickEnabled : p === "Twitch" ? effectiveTwitchEnabled : effectiveYoutubeEnabled;
        return Boolean(s?.trim()) && on;
      }).length;
      const chipLocked = (enabled) => enabled && (platformFiltersOn <= 1 || channelPlatformsOn <= 1);
      return /* @__PURE__ */ jsxDEV("div", { className: "flex flex-col gap-1.5 min-w-0 w-full", children: [
        /* @__PURE__ */ jsxDEV("div", { className: "flex flex-wrap items-center gap-1.5 min-w-0", children: ["Kick", "Twitch", "YouTube"].map((platform) => {
          const slug = platform === "Kick" ? ch.kickSlug : platform === "Twitch" ? ch.twitchSlug : ch.youtubeSlug;
          if (!slug?.trim()) return null;
          const enabled = platform === "Kick" ? effectiveKickEnabled : platform === "Twitch" ? effectiveTwitchEnabled : effectiveYoutubeEnabled;
          const color = platform === "Kick" ? "#53fc18" : platform === "Twitch" ? "#9146FF" : YOUTUBE_COLOR;
          const setEnabled = platform === "Kick" ? setKickEnabled : platform === "Twitch" ? setTwitchEnabled : setYoutubeEnabled;
          const loading = channelsLoading;
          const editing = editingSlug?.channelId === ch.id && editingSlug.platform === platform;
          return /* @__PURE__ */ jsxDEV("div", { className: "group relative flex items-center shrink-0", children: [
            editing ? /* @__PURE__ */ jsxDEV(
              "input",
              {
                type: "text",
                value: editingSlugValue,
                onChange: (e) => setEditingSlugValue(e.target.value),
                onKeyDown: (e) => {
                  if (e.key === "Enter") commitEditPlatformSlug();
                  if (e.key === "Escape") setEditingSlug(null);
                },
                onBlur: commitEditPlatformSlug,
                autoFocus: true,
                className: "w-28 bg-zinc-950 border text-white font-mono text-[10px] px-1.5 py-0.5 focus:outline-none",
                style: { borderColor: color }
              },
              void 0,
              false,
              {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 219,
                columnNumber: 21
              },
              this
            ) : /* @__PURE__ */ jsxDEV(
              "div",
              {
                role: "button",
                tabIndex: 0,
                onClick: () => {
                  if (chipLocked(enabled)) return;
                  setEnabled((v) => !v);
                },
                onKeyDown: (e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    if (chipLocked(enabled)) return;
                    setEnabled((v) => !v);
                  }
                },
                title: chipLocked(enabled) ? t("At least one platform filter must stay on") : void 0,
                className: `flex items-center gap-1 px-2 py-0.5 border font-mono text-[10px] uppercase font-bold cursor-pointer select-none ${enabled ? "" : "opacity-40"}`,
                style: enabled ? { borderColor: color, color } : { borderColor: "#3f3f46" },
                children: [
                  /* @__PURE__ */ jsxDEV(
                    "input",
                    {
                      type: "checkbox",
                      checked: enabled,
                      readOnly: true,
                      tabIndex: -1,
                      className: "vod-cb-sm pointer-events-none",
                      style: vodCheckboxStyle(color)
                    },
                    void 0,
                    false,
                    {
                      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                      lineNumber: 250,
                      columnNumber: 19
                    },
                    this
                  ),
                  /* @__PURE__ */ jsxDEV("span", { children: platform }, void 0, false, {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 252,
                    columnNumber: 19
                  }, this),
                  /* @__PURE__ */ jsxDEV("span", { className: "text-zinc-500 normal-case font-normal", children: slug }, void 0, false, {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 253,
                    columnNumber: 19
                  }, this),
                  /* @__PURE__ */ jsxDEV("span", { className: "inline-flex w-3 h-3 shrink-0 items-center justify-center", children: loading ? /* @__PURE__ */ jsxDEV(Loader2, { size: 9, className: "animate-spin" }, void 0, false, {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 255,
                    columnNumber: 32
                  }, this) : null }, void 0, false, {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 254,
                    columnNumber: 19
                  }, this)
                ]
              },
              void 0,
              true,
              {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 230,
                columnNumber: 21
              },
              this
            ),
            !editing && /* @__PURE__ */ jsxDEV(
              "button",
              {
                type: "button",
                title: `Edit ${platform} name`,
                onClick: (e) => {
                  e.stopPropagation();
                  startEditPlatformSlug(ch.id, platform);
                },
                className: "absolute -top-1 -right-1 opacity-0 group-hover:opacity-100 p-0.5 bg-zinc-900 border rounded-sm",
                style: { borderColor: color, color },
                children: /* @__PURE__ */ jsxDEV(Pencil, { size: 9 }, void 0, false, {
                  fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                  lineNumber: 267,
                  columnNumber: 19
                }, this)
              },
              void 0,
              false,
              {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 260,
                columnNumber: 21
              },
              this
            )
          ] }, platform, true, {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 217,
            columnNumber: 19
          }, this);
        }) }, void 0, false, {
          fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
          lineNumber: 191,
          columnNumber: 7
        }, this),
        (() => {
          const hidden = hiddenPlatformCounts(selectedChannel, effectiveFlags, channelContentFilter);
          if (hidden.length === 0) return null;
          return /* @__PURE__ */ jsxDEV("div", { className: "flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[9px] text-zinc-500", children: hidden.map(
            ({ platform, count }) => /* @__PURE__ */ jsxDEV(
              "button",
              {
                type: "button",
                onClick: () => {
                  if (platform === "Kick") setKickEnabled(true);
                  else if (platform === "Twitch") setTwitchEnabled(true);
                  else
                    setYoutubeEnabled(true);
                },
                className: "underline decoration-dotted underline-offset-2 hover:text-zinc-300",
                children: t("{platform}: {n} hidden by filter — show", { platform, n: count })
              },
              platform,
              false,
              {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 284,
                columnNumber: 19
              },
              this
            )
          ) }, void 0, false, {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 282,
            columnNumber: 17
          }, this);
        })(),
        /* @__PURE__ */ jsxDEV("div", { className: "flex flex-wrap items-center gap-1.5 font-mono text-[10px] uppercase w-full min-w-0 pt-0.5", children: [
          /* @__PURE__ */ jsxDEV("span", { className: "text-zinc-500 shrink-0", children: "Show:" }, void 0, false, {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 301,
            columnNumber: 9
          }, this),
          /* @__PURE__ */ jsxDEV(
            "button",
            {
              type: "button",
              onClick: () => setChannelContentFilter("vods"),
              className: `px-2 py-0.5 border font-bold ${channelContentFilter === "vods" ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
              children: youtubePlatformOnly ? t("Videos") : t("VODs")
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 302,
              columnNumber: 9
            },
            this
          ),
          /* @__PURE__ */ jsxDEV(
            "button",
            {
              type: "button",
              onClick: () => setChannelContentFilter("shorts"),
              className: `px-2 py-0.5 border font-bold ${channelContentFilter === "shorts" ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
              children: t("Shorts")
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 313,
              columnNumber: 9
            },
            this
          ),
          /* @__PURE__ */ jsxDEV(
            "button",
            {
              type: "button",
              onClick: () => setChannelContentFilter("clips"),
              className: `px-2 py-0.5 border font-bold ${channelContentFilter === "clips" ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
              children: t("Clips")
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 324,
              columnNumber: 9
            },
            this
          ),
          youtubePlatformOnly && /* @__PURE__ */ jsxDEV(
            "button",
            {
              type: "button",
              onClick: () => setChannelContentFilter("streams"),
              className: `px-2 py-0.5 border font-bold ${channelContentFilter === "streams" ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
              children: "VODs"
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 336,
              columnNumber: 15
            },
            this
          )
        ] }, void 0, true, {
          fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
          lineNumber: 300,
          columnNumber: 7
        }, this),
        channelContentFilter === "clips" && !youtubePlatformOnly && /* @__PURE__ */ jsxDEV("div", { className: "flex flex-wrap items-center gap-1 font-mono text-[9px] uppercase w-full min-w-0 pt-0.5", children: [
          /* @__PURE__ */ jsxDEV("span", { className: "text-zinc-500 shrink-0 mr-1", children: t("Range:") }, void 0, false, {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 351,
            columnNumber: 11
          }, this),
          [
            { label: t("Today"), days: 1 },
            { label: "1–7d", days: 7 },
            { label: "7–14d", days: 14 },
            { label: "14d–1mo", days: 30 },
            { label: "1–6mo", days: 180 },
            { label: "6mo–1y", days: 365 },
            { label: "All", days: 0 }
          ].map(
            (r) => /* @__PURE__ */ jsxDEV(
              "button",
              {
                type: "button",
                onClick: () => setClipRangeDays(r.days),
                className: `px-1.5 py-0.5 border ${clipRangeDays === r.days ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
                children: r.label
              },
              r.label,
              false,
              {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 361,
                columnNumber: 15
              },
              this
            )
          ),
          /* @__PURE__ */ jsxDEV("span", { className: "text-zinc-500 shrink-0 ml-2 mr-1", children: t("Sort:") }, void 0, false, {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 374,
            columnNumber: 11
          }, this),
          /* @__PURE__ */ jsxDEV(
            "button",
            {
              type: "button",
              onClick: () => setClipSort("date"),
              className: `px-1.5 py-0.5 border ${clipSort === "date" ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
              children: t("Newest")
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 375,
              columnNumber: 11
            },
            this
          ),
          /* @__PURE__ */ jsxDEV(
            "button",
            {
              type: "button",
              onClick: () => setClipSort("views"),
              className: `px-1.5 py-0.5 border ${clipSort === "views" ? "border-white text-white bg-zinc-900" : "border-zinc-700 text-zinc-500 hover:text-white"}`,
              children: t("Most Views")
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 386,
              columnNumber: 11
            },
            this
          )
        ] }, void 0, true, {
          fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
          lineNumber: 350,
          columnNumber: 13
        }, this)
      ] }, void 0, true, {
        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
        lineNumber: 190,
        columnNumber: 11
      }, this);
    })(),
    channelsLoading && visibleChannelVideos.length === 0 ? /* @__PURE__ */ jsxDEV("div", { className: "flex justify-center py-4 text-zinc-500", children: /* @__PURE__ */ jsxDEV(Loader2, { size: 18, className: "animate-spin" }, void 0, false, {
      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
      lineNumber: 404,
      columnNumber: 11
    }, this) }, void 0, false, {
      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
      lineNumber: 403,
      columnNumber: 7
    }, this) : visibleChannelVideos.length === 0 ? /* @__PURE__ */ jsxDEV(Fragment, { children: [
      selectedChannelFirstLiveEntry && /* @__PURE__ */ jsxDEV(
        "div",
        {
          role: "button",
          tabIndex: 0,
          onClick: () => void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries, selectedChannel?.displayName, selectedChannel),
          onKeyDown: (e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries);
            }
          },
          onMouseEnter: () => void prefetchLiveSession(selectedChannelFirstLiveEntry),
          className: "flex items-center gap-1.5 px-1.5 py-1 rounded border border-red-800/40 bg-zinc-800/20 hover:bg-zinc-800/50 cursor-pointer",
          children: [
            /* @__PURE__ */ jsxDEV("span", { className: "h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse shrink-0" }, void 0, false, {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 417,
              columnNumber: 15
            }, this),
            /* @__PURE__ */ jsxDEV("span", { className: "text-[9px] font-bold text-red-400 shrink-0", children: t("● LIVE") }, void 0, false, {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 418,
              columnNumber: 15
            }, this),
            /* @__PURE__ */ jsxDEV("span", { className: "text-[10px] text-zinc-300 truncate", children: selectedChannelFirstLiveEntry.title }, void 0, false, {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 419,
              columnNumber: 15
            }, this),
            /* @__PURE__ */ jsxDEV("span", { className: "text-[9px] text-zinc-500 shrink-0 ml-auto", children: t("LIVE") }, void 0, false, {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 420,
              columnNumber: 15
            }, this),
            selectedChannelFirstLiveEntry.viewers != null && /* @__PURE__ */ jsxDEV("span", { className: "text-[9px] text-zinc-500 shrink-0", children: [
              selectedChannelFirstLiveEntry.viewers,
              "w"
            ] }, void 0, true, {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 422,
              columnNumber: 11
            }, this)
          ]
        },
        void 0,
        true,
        {
          fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
          lineNumber: 409,
          columnNumber: 9
        },
        this
      ),
      /* @__PURE__ */ jsxDEV("p", { className: "text-center text-zinc-600 font-mono text-[10px] py-3", children: channelContentFilter === "shorts" ? t("No shorts") : channelContentFilter === "clips" ? t("No clips") : channelContentFilter === "streams" ? t("No VODs") : youtubePlatformOnly ? t("No videos") : t("No VODs") }, void 0, false, {
        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
        lineNumber: 426,
        columnNumber: 11
      }, this)
    ] }, void 0, true, {
      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
      lineNumber: 407,
      columnNumber: 7
    }, this) : /* @__PURE__ */ jsxDEV("div", { className: "flex flex-col gap-1", children: [
      selectedChannelVodUrls.size > 0 && /* @__PURE__ */ jsxDEV("div", { className: "flex items-center justify-between mb-1", children: [
        /* @__PURE__ */ jsxDEV("label", { className: "flex items-center gap-1.5 text-[9px] font-mono text-zinc-500 cursor-pointer hover:text-zinc-300", children: [
          /* @__PURE__ */ jsxDEV(
            "input",
            {
              type: "checkbox",
              checked: selectedChannelVodUrls.size === visibleChannelVideos.length,
              onChange: () => {
                if (selectedChannelVodUrls.size === visibleChannelVideos.length) {
                  setSelectedChannelVodUrls(/* @__PURE__ */ new Set());
                } else {
                  setSelectedChannelVodUrls(new Set(visibleChannelVideos.map((v) => buildVodUrl(v))));
                }
              },
              className: "shrink-0",
              style: vodCheckboxStyle("#a1a1aa")
            },
            void 0,
            false,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 441,
              columnNumber: 17
            },
            this
          ),
          t("Select all")
        ] }, void 0, true, {
          fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
          lineNumber: 440,
          columnNumber: 15
        }, this),
        /* @__PURE__ */ jsxDEV(
          "button",
          {
            type: "button",
            onClick: handleBulkDownloadChannelVods,
            className: platformBulkDownloadBtn(bulkDownloadPlatform, bulkDownloadPlatforms.size > 1),
            children: [
              /* @__PURE__ */ jsxDEV(Download, { size: 10 }, void 0, false, {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 461,
                columnNumber: 17
              }, this),
              " ",
              t("Download {count}", { count: selectedChannelVodUrls.size })
            ]
          },
          void 0,
          true,
          {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 456,
            columnNumber: 15
          },
          this
        )
      ] }, void 0, true, {
        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
        lineNumber: 439,
        columnNumber: 9
      }, this),
      /* @__PURE__ */ jsxDEV("div", { className: `flex flex-col gap-1 transition-opacity duration-150 ${channelsLoading ? "opacity-60" : ""}`, children: [
        selectedChannelFirstLiveEntry && /* @__PURE__ */ jsxDEV(
          "div",
          {
            role: "button",
            tabIndex: 0,
            onClick: () => void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries, selectedChannel?.displayName, selectedChannel),
            onKeyDown: (e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                void openLivePreview(selectedChannelFirstLiveEntry, selectedChannelLiveEntries);
              }
            },
            onMouseEnter: () => void prefetchLiveSession(selectedChannelFirstLiveEntry),
            className: "flex items-center gap-1.5 px-1.5 py-1 rounded border border-red-800/40 bg-zinc-800/20 hover:bg-zinc-800/50 cursor-pointer",
            children: [
              /* @__PURE__ */ jsxDEV("span", { className: "h-1.5 w-1.5 rounded-full bg-red-500 animate-pulse shrink-0" }, void 0, false, {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 475,
                columnNumber: 15
              }, this),
              /* @__PURE__ */ jsxDEV("span", { className: "text-[9px] font-bold text-red-400 shrink-0", children: t("● LIVE") }, void 0, false, {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 476,
                columnNumber: 15
              }, this),
              /* @__PURE__ */ jsxDEV("span", { className: "text-[10px] text-zinc-300 truncate", children: selectedChannelFirstLiveEntry.title }, void 0, false, {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 477,
                columnNumber: 15
              }, this),
              /* @__PURE__ */ jsxDEV("span", { className: "text-[9px] text-zinc-500 shrink-0 ml-auto", children: t("LIVE") }, void 0, false, {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 478,
                columnNumber: 15
              }, this),
              selectedChannelFirstLiveEntry.viewers != null && /* @__PURE__ */ jsxDEV("span", { className: "text-[9px] text-zinc-500 shrink-0", children: [
                selectedChannelFirstLiveEntry.viewers,
                "w"
              ] }, void 0, true, {
                fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                lineNumber: 480,
                columnNumber: 13
              }, this)
            ]
          },
          void 0,
          true,
          {
            fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
            lineNumber: 467,
            columnNumber: 11
          },
          this
        ),
        visibleChannelVideos.map((v, i) => {
          const fullUrl = buildVodUrl(v);
          const subline = channelVodSubline(v);
          const durSec = channelVideoDurationSec(v);
          const isClipItem = v.content_kind === "clip" || isClipLikeFilter(channelContentFilter);
          const isShortItem = isShortsVideo(v);
          const isMembersOnly = isMembersOnlyVideo(v);
          const isSyntheticYt = (v.platform || "").toLowerCase() === "youtube" && isSyntheticArchiveId(v.id);
          const isActiveVod = url.trim() === fullUrl.trim();
          const rowAccent = platformAccentColor(v.platform);
          const rowBorder = platformActiveBorder(v.platform);
          const earlyPreviewSession = () => {
            if (isSyntheticYt) return;
            startEarlyPreviewSession({
              url: fullUrl,
              durationSec: durSec ?? 0,
              preferHeight: initialPreviewPreferHeight(
                isClipItem,
                measurePlayerHeightCap(null),
                { youtube: isYoutubePlatformLabel(v.platform) }
              )
            });
          };
          return /* @__PURE__ */ jsxDEV(
            "div",
            {
              role: "button",
              tabIndex: isSyntheticYt ? -1 : 0,
              "aria-disabled": isSyntheticYt || void 0,
              title: isSyntheticYt ? t("Live chat capture — no video") : void 0,
              "data-vod-row": "true",
              "data-vod-platform": (v.platform || "").toLowerCase(),
              "data-youtube-warm": isYoutubePlatformLabel(v.platform) && !isMembersOnly && !isClipItem && !isShortItem ? fullUrl : void 0,
              onPointerDown: earlyPreviewSession,
              onFocus: earlyPreviewSession,
              onClick: () => {
                if (isSyntheticYt) return;
                selectVod(fullUrl, {
                  platform: v.platform,
                  platformListIndex: v.platformListIndex,
                  isClip: isClipItem
                }, {
                  durationSec: durSec ?? void 0,
                  title: v.title || void 0,
                  thumbnailUrl: v.thumbnail_url ?? void 0,
                  createdAt: v.created_at ?? null,
                  views: v.views ?? null,
                  channel: v.channel,
                  skipNetwork: true
                });
              },
              onMouseEnter: () => {
                const warmKind = channelRowWarmKind(v.platform, {
                  membersOnly: isMembersOnly,
                  clip: isClipItem,
                  short: isShortItem
                });
                if (warmKind === "youtube") {
                  warmYoutubePreview(fullUrl);
                  warmYoutubePreviewFull(fullUrl, 1e3);
                } else if (warmKind === "vod") {
                  warmTwitchVodPreview(fullUrl);
                }
              },
              onMouseLeave: () => {
                if (isYoutubePlatformLabel(v.platform) && !isMembersOnly) cancelWarmYoutubePreviewFull(fullUrl);
              },
              onKeyDown: (e) => {
                if (isSyntheticYt) return;
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  selectVod(fullUrl, {
                    platform: v.platform,
                    platformListIndex: v.platformListIndex,
                    isClip: isClipItem
                  }, {
                    durationSec: durSec ?? void 0,
                    title: v.title || void 0,
                    thumbnailUrl: v.thumbnail_url ?? void 0,
                    createdAt: v.created_at ?? null,
                    views: v.views ?? null,
                    channel: v.channel,
                    skipNetwork: true
                  });
                }
              },
              "data-frame-card": frameMode ? fullUrl : void 0,
              draggable: frameMode || void 0,
              onDragStart: frameMode ? (e) => {
                e.dataTransfer.setData("text/plain", fullUrl);
                e.dataTransfer.effectAllowed = "move";
              } : void 0,
              className: `flex items-center gap-1 border bg-zinc-950 px-2 py-1.5 hover:border-zinc-600 hover:text-white ${isSyntheticYt ? "cursor-not-allowed" : "cursor-pointer group"} ${isActiveVod ? `${rowBorder} bg-zinc-900` : "border-zinc-800"}`,
              children: [
                /* @__PURE__ */ jsxDEV(
                  "label",
                  {
                    className: "flex items-center self-stretch pl-2 -ml-2 pr-1 cursor-pointer",
                    onClick: (e) => {
                      e.preventDefault();
                      e.stopPropagation();
                      if (isSyntheticYt) return;
                      toggleChannelVodSelection(fullUrl);
                    },
                    children: /* @__PURE__ */ jsxDEV(
                      "input",
                      {
                        type: "checkbox",
                        checked: selectedChannelVodUrls.has(fullUrl),
                        readOnly: true,
                        tabIndex: -1,
                        disabled: isSyntheticYt,
                        className: "shrink-0 pointer-events-none",
                        style: vodCheckboxStyle(rowAccent)
                      },
                      void 0,
                      false,
                      {
                        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                        lineNumber: 621,
                        columnNumber: 19
                      },
                      this
                    )
                  },
                  void 0,
                  false,
                  {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 612,
                    columnNumber: 17
                  },
                  this
                ),
                /* @__PURE__ */ jsxDEV("span", { className: "@max-xs:hidden shrink-0", children: /* @__PURE__ */ jsxDEV(ChannelClipThumb, { video: v }, void 0, false, {
                  fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                  lineNumber: 631,
                  columnNumber: 59
                }, this) }, void 0, false, {
                  fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                  lineNumber: 631,
                  columnNumber: 17
                }, this),
                /* @__PURE__ */ jsxDEV("span", { className: "@max-xs:hidden shrink-0", children: /* @__PURE__ */ jsxDEV(ChannelListIndexBadge, { platform: v.platform, index: v.platformListIndex }, void 0, false, {
                  fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                  lineNumber: 632,
                  columnNumber: 59
                }, this) }, void 0, false, {
                  fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                  lineNumber: 632,
                  columnNumber: 17
                }, this),
                /* @__PURE__ */ jsxDEV("div", { className: "flex-1 min-w-0 text-left text-[11px] font-mono text-zinc-300 group-hover:text-white", children: [
                  /* @__PURE__ */ jsxDEV("span", { className: "truncate flex items-center gap-1", children: [
                    /* @__PURE__ */ jsxDEV(PlatformVodIcon, { platform: v.platform }, void 0, false, {
                      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                      lineNumber: 635,
                      columnNumber: 21
                    }, this),
                    /* @__PURE__ */ jsxDEV("span", { className: "truncate", children: [
                      v.title || t("Untitled"),
                      v.channel_language ? /* @__PURE__ */ jsxDEV(
                        "span",
                        {
                          title: `Channel language: ${v.channel_language}`,
                          className: "ml-1 shrink-0 border border-zinc-700 px-1 py-px text-[8px] font-bold uppercase tracking-wider text-zinc-400",
                          children: v.channel_language
                        },
                        void 0,
                        false,
                        {
                          fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                          lineNumber: 639,
                          columnNumber: 23
                        },
                        this
                      ) : null
                    ] }, void 0, true, {
                      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                      lineNumber: 636,
                      columnNumber: 21
                    }, this)
                  ] }, void 0, true, {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 634,
                    columnNumber: 19
                  }, this),
                  subline && /* @__PURE__ */ jsxDEV("span", { className: "text-[11px] text-zinc-300 block truncate font-medium", children: subline }, void 0, false, {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 649,
                    columnNumber: 19
                  }, this)
                ] }, void 0, true, {
                  fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                  lineNumber: 633,
                  columnNumber: 17
                }, this),
                isMembersOnly ? /* @__PURE__ */ jsxDEV(
                  "span",
                  {
                    title: t("Members-only video — preview requires channel membership"),
                    className: "shrink-0 border border-amber-900 px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider text-amber-600 flex items-center gap-0.5 cursor-not-allowed",
                    children: [
                      /* @__PURE__ */ jsxDEV(Eye, { size: 10 }, void 0, false, {
                        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                        lineNumber: 659,
                        columnNumber: 21
                      }, this),
                      "Members"
                    ]
                  },
                  void 0,
                  true,
                  {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 655,
                    columnNumber: 17
                  },
                  this
                ) : isSyntheticYt ? /* @__PURE__ */ jsxDEV(
                  "span",
                  {
                    title: t("Live chat capture — no video"),
                    className: "shrink-0 border border-zinc-800 px-1.5 py-0.5 text-[8px] font-bold uppercase tracking-wider text-zinc-600 flex items-center gap-0.5 cursor-not-allowed",
                    children: [
                      /* @__PURE__ */ jsxDEV(Eye, { size: 10 }, void 0, false, {
                        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                        lineNumber: 667,
                        columnNumber: 21
                      }, this),
                      "Chat only"
                    ]
                  },
                  void 0,
                  true,
                  {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 663,
                    columnNumber: 17
                  },
                  this
                ) : /* @__PURE__ */ jsxDEV(
                  "button",
                  {
                    type: "button",
                    title: isClipItem ? t("Preview clip") : t("Preview VOD"),
                    onPointerDown: earlyPreviewSession,
                    onFocus: earlyPreviewSession,
                    onMouseEnter: () => {
                      const warmKind = channelRowWarmKind(v.platform, { clip: isClipItem });
                      if (warmKind === "youtube") {
                        warmYoutubePreview(fullUrl);
                        warmYoutubePreviewFull(fullUrl, 1e3);
                      } else if (warmKind === "vod") {
                        warmTwitchVodPreview(fullUrl);
                      }
                    },
                    onClick: (e) => {
                      e.stopPropagation();
                      void openExplorePlayer(v);
                    },
                    className: "shrink-0 border border-zinc-700 px-1 py-0.5 text-[8px] font-bold uppercase text-zinc-400 hover:border-white hover:text-white flex items-center gap-0.5",
                    children: [
                      /* @__PURE__ */ jsxDEV(Eye, { size: 10 }, void 0, false, {
                        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                        lineNumber: 693,
                        columnNumber: 19
                      }, this),
                      "Preview"
                    ]
                  },
                  void 0,
                  true,
                  {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 671,
                    columnNumber: 17
                  },
                  this
                ),
                /* @__PURE__ */ jsxDEV(
                  "button",
                  {
                    type: "button",
                    title: isSyntheticYt ? t("Live chat capture — no video") : t("Open in browser"),
                    disabled: isSyntheticYt,
                    onClick: (e) => {
                      e.stopPropagation();
                      window.open(fullUrl, "_blank", "noopener,noreferrer");
                    },
                    className: "text-zinc-600 hover:text-white p-1 shrink-0 @max-xs:hidden disabled:opacity-40 disabled:cursor-not-allowed disabled:hover:text-zinc-600",
                    children: /* @__PURE__ */ jsxDEV(ExternalLink, { size: 11 }, void 0, false, {
                      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                      lineNumber: 707,
                      columnNumber: 19
                    }, this)
                  },
                  void 0,
                  false,
                  {
                    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
                    lineNumber: 697,
                    columnNumber: 17
                  },
                  this
                )
              ]
            },
            `${v.platform}-${v.id}-${i}`,
            true,
            {
              fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
              lineNumber: 522,
              columnNumber: 15
            },
            this
          );
        })
      ] }, void 0, true, {
        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
        lineNumber: 465,
        columnNumber: 11
      }, this)
    ] }, void 0, true, {
      fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
      lineNumber: 437,
      columnNumber: 7
    }, this),
    canExpandChannelList && /* @__PURE__ */ jsxDEV(
      "button",
      {
        type: "button",
        onClick: handleExpandChannelList,
        className: "text-[10px] font-mono text-zinc-500 hover:text-white uppercase",
        children: [
          "+",
          CHANNEL_EXPAND_STEP,
          " more"
        ]
      },
      void 0,
      true,
      {
        fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
        lineNumber: 716,
        columnNumber: 7
      },
      this
    )
  ] }, void 0, true, {
    fileName: "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx",
    lineNumber: 178,
    columnNumber: 5
  }, this);
}
_s(SelectedChannelPanel, "82N5KF9nLzZ6+2WH7KIjzIXRkLw=", false, function() {
  return [useI18n];
});
_c = SelectedChannelPanel;
var _c;
$RefreshReg$(_c, "SelectedChannelPanel");
import * as RefreshRuntime from "/@react-refresh";
const inWebWorker = typeof WorkerGlobalScope !== "undefined" && self instanceof WorkerGlobalScope;
if (import.meta.hot && !inWebWorker) {
  if (!window.$RefreshReg$) {
    throw new Error(
      "@vitejs/plugin-react can't detect preamble. Something is wrong."
    );
  }
  RefreshRuntime.__hmr_import(import.meta.url).then((currentExports) => {
    RefreshRuntime.registerExportsForReactRefresh("C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx", currentExports);
    import.meta.hot.accept((nextExports) => {
      if (!nextExports) return;
      const invalidateMessage = RefreshRuntime.validateRefreshBoundaryAndEnqueueUpdate("C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx", currentExports, nextExports);
      if (invalidateMessage) import.meta.hot.invalidate(invalidateMessage);
    });
  });
}
function $RefreshReg$(type, id) {
  return RefreshRuntime.register(type, "C:/Users/Administrador/Desktop/Nova pasta (3)/TESTE/VOD.RIP/src/panels/SelectedChannelPanel.tsx " + id);
}
function $RefreshSig$() {
  return RefreshRuntime.createSignatureFunctionForTransform();
}

//# sourceMappingURL=data:application/json;base64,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O0FBQUE7QUFBQTtBQUFBLE1BRnhCO0FBQUE7QUFBQTtBQUFBO0FBQUE7QUFBQTtBQUFBO0FBQUE7QUFBQSxJQUdBO0FBQUEsT0E3aEJKO0FBQUE7QUFBQTtBQUFBO0FBQUEsU0EraEJBO0FBRUo7QUFBQ3VFLEdBOWtCdUJoRCxzQkFBb0I7QUFBQSxVQTBDNUIzQixPQUFPO0FBQUE7QUFBQSxLQTFDQzJCO0FBQW9CLElBQUFrSTtBQUFBLGFBQUFBLElBQUEiLCJuYW1lcyI6WyJEb3dubG9hZCIsIkV5ZSIsIkV4dGVybmFsTGluayIsIkxvYWRlcjIiLCJQZW5jaWwiLCJ1c2VJMThuIiwiYnVpbGRWb2RVcmwiLCJjaGFubmVsVmlkZW9EdXJhdGlvblNlYyIsImNoYW5uZWxWb2RTdWJsaW5lIiwiQ0hBTk5FTF9FWFBBTkRfU1RFUCIsImhpZGRlblBsYXRmb3JtQ291bnRzIiwiaXNNZW1iZXJzT25seVZpZGVvIiwiaXNTeW50aGV0aWNBcmNoaXZlSWQiLCJpc1lvdXR1YmVQbGF0Zm9ybUxhYmVsIiwiaXNDbGlwTGlrZUZpbHRlciIsImlzU2hvcnRzVmlkZW8iLCJZT1VUVUJFX0NPTE9SIiwicGxhdGZvcm1BY2NlbnRDb2xvciIsInBsYXRmb3JtQWN0aXZlQm9yZGVyIiwidm9kQ2hlY2tib3hTdHlsZSIsInBsYXRmb3JtQnVsa0Rvd25sb2FkQnRuIiwiY2FuY2VsV2FybVlvdXR1YmVQcmV2aWV3RnVsbCIsImNoYW5uZWxSb3dXYXJtS2luZCIsImluaXRpYWxQcmV2aWV3UHJlZmVySGVpZ2h0IiwibWVhc3VyZVBsYXllckhlaWdodENhcCIsInN0YXJ0RWFybHlQcmV2aWV3U2Vzc2lvbiIsIndhcm1Ud2l0Y2hWb2RQcmV2aWV3Iiwid2FybVlvdXR1YmVQcmV2aWV3Iiwid2FybVlvdXR1YmVQcmV2aWV3RnVsbCIsIkNoYW5uZWxDbGlwVGh1bWIiLCJDaGFubmVsTGlzdEluZGV4QmFkZ2UiLCJQbGF0Zm9ybVZvZEljb24iLCJTZWxlY3RlZENoYW5uZWxQYW5lbCIsImNoYW5uZWwiLCJjaCIsInNlbGVjdGVkQ2hhbm5lbCIsImVmZmVjdGl2ZUZsYWdzIiwiZWZmZWN0aXZlS2lja0VuYWJsZWQiLCJlZmZlY3RpdmVUd2l0Y2hFbmFibGVkIiwiZWZmZWN0aXZlWW91dHViZUVuYWJsZWQiLCJzZXRLaWNrRW5hYmxlZCIsInNldFR3aXRjaEVuYWJsZWQiLCJzZXRZb3V0dWJlRW5hYmxlZCIsInlvdXR1YmVQbGF0Zm9ybU9ubHkiLCJjaGFubmVsQ29udGVudEZpbHRlciIsInNldENoYW5uZWxDb250ZW50RmlsdGVyIiwiY2xpcFJhbmdlRGF5cyIsInNldENsaXBSYW5nZURheXMiLCJjbGlwU29ydCIsInNldENsaXBTb3J0IiwiZWRpdGluZ1NsdWciLCJlZGl0aW5nU2x1Z1ZhbHVlIiwic2V0RWRpdGluZ1NsdWciLCJzZXRFZGl0aW5nU2x1Z1ZhbHVlIiwic3RhcnRFZGl0UGxhdGZvcm1TbHVnIiwiY29tbWl0RWRpdFBsYXRmb3JtU2x1ZyIsImNoYW5uZWxzTG9hZGluZyIsInZpc2libGVDaGFubmVsVmlkZW9zIiwic2VsZWN0ZWRDaGFubmVsVm9kVXJscyIsInNldFNlbGVjdGVkQ2hhbm5lbFZvZFVybHMiLCJ0b2dnbGVDaGFubmVsVm9kU2VsZWN0aW9uIiwib25CdWxrRG93bmxvYWRTZWxlY3RlZCIsImhhbmRsZUJ1bGtEb3dubG9hZENoYW5uZWxWb2RzIiwiYnVsa0Rvd25sb2FkUGxhdGZvcm0iLCJidWxrRG93bmxvYWRQbGF0Zm9ybXMiLCJjYW5FeHBhbmRDaGFubmVsTGlzdCIsIm9uRXhwYW5kQ2hhbm5lbExpc3QiLCJoYW5kbGVFeHBhbmRDaGFubmVsTGlzdCIsInNlbGVjdGVkQ2hhbm5lbEZpcnN0TGl2ZUVudHJ5Iiwic2VsZWN0ZWRDaGFubmVsTGl2ZUVudHJpZXMiLCJvbk9wZW5MaXZlIiwib3BlbkxpdmVQcmV2aWV3Iiwib25QcmVmZXRjaExpdmUiLCJwcmVmZXRjaExpdmVTZXNzaW9uIiwib25TZWxlY3RWb2QiLCJzZWxlY3RWb2QiLCJvbk9wZW5FeHBsb3JlIiwib3BlbkV4cGxvcmVQbGF5ZXIiLCJmcmFtZU1vZGUiLCJ1cmwiLCJfcyIsInQiLCJwbGF0Zm9ybUZpbHRlcnNPbiIsIk51bWJlciIsImNoYW5uZWxQbGF0Zm9ybXNPbiIsImZpbHRlciIsInAiLCJzIiwia2lja1NsdWciLCJ0d2l0Y2hTbHVnIiwieW91dHViZVNsdWciLCJvbiIsIkJvb2xlYW4iLCJ0cmltIiwibGVuZ3RoIiwiY2hpcExvY2tlZCIsImVuYWJsZWQiLCJtYXAiLCJwbGF0Zm9ybSIsInNsdWciLCJjb2xvciIsInNldEVuYWJsZWQiLCJsb2FkaW5nIiwiZWRpdGluZyIsImNoYW5uZWxJZCIsImlkIiwiZSIsInRhcmdldCIsInZhbHVlIiwia2V5IiwiYm9yZGVyQ29sb3IiLCJ2IiwicHJldmVudERlZmF1bHQiLCJ1bmRlZmluZWQiLCJzdG9wUHJvcGFnYXRpb24iLCJoaWRkZW4iLCJjb3VudCIsIm4iLCJsYWJlbCIsImRheXMiLCJyIiwiZGlzcGxheU5hbWUiLCJ0aXRsZSIsInZpZXdlcnMiLCJzaXplIiwiU2V0IiwiaSIsImZ1bGxVcmwiLCJzdWJsaW5lIiwiZHVyU2VjIiwiaXNDbGlwSXRlbSIsImNvbnRlbnRfa2luZCIsImlzU2hvcnRJdGVtIiwiaXNNZW1iZXJzT25seSIsImlzU3ludGhldGljWXQiLCJ0b0xvd2VyQ2FzZSIsImlzQWN0aXZlVm9kIiwicm93QWNjZW50Iiwicm93Qm9yZGVyIiwiZWFybHlQcmV2aWV3U2Vzc2lvbiIsImR1cmF0aW9uU2VjIiwicHJlZmVySGVpZ2h0IiwieW91dHViZSIsInBsYXRmb3JtTGlzdEluZGV4IiwiaXNDbGlwIiwidGh1bWJuYWlsVXJsIiwidGh1bWJuYWlsX3VybCIsImNyZWF0ZWRBdCIsImNyZWF0ZWRfYXQiLCJ2aWV3cyIsInNraXBOZXR3b3JrIiwid2FybUtpbmQiLCJtZW1iZXJzT25seSIsImNsaXAiLCJzaG9ydCIsImRhdGFUcmFuc2ZlciIsInNldERhdGEiLCJlZmZlY3RBbGxvd2VkIiwiaGFzIiwiY2hhbm5lbF9sYW5ndWFnZSIsIndpbmRvdyIsIm9wZW4iLCJfYyJdLCJpZ25vcmVMaXN0IjpbXSwic291cmNlcyI6WyJTZWxlY3RlZENoYW5uZWxQYW5lbC50c3giXSwic291cmNlc0NvbnRlbnQiOlsiaW1wb3J0IHR5cGUgeyBEaXNwYXRjaCwgU2V0U3RhdGVBY3Rpb24gfSBmcm9tICdyZWFjdCc7XHJcbmltcG9ydCB7IERvd25sb2FkLCBFeWUsIEV4dGVybmFsTGluaywgTG9hZGVyMiwgUGVuY2lsIH0gZnJvbSAnbHVjaWRlLXJlYWN0JztcclxuaW1wb3J0IHsgdXNlSTE4biB9IGZyb20gJy4uL2kxOG4nO1xyXG5pbXBvcnQge1xyXG4gIGJ1aWxkVm9kVXJsLFxyXG4gIGNoYW5uZWxWaWRlb0R1cmF0aW9uU2VjLFxyXG4gIGNoYW5uZWxWb2RTdWJsaW5lLFxyXG4gIENIQU5ORUxfRVhQQU5EX1NURVAsXHJcbiAgaGlkZGVuUGxhdGZvcm1Db3VudHMsXHJcbiAgaXNNZW1iZXJzT25seVZpZGVvLFxyXG4gIGlzU3ludGhldGljQXJjaGl2ZUlkLFxyXG4gIGlzWW91dHViZVBsYXRmb3JtTGFiZWwsXHJcbn0gZnJvbSAnLi4vY2hhbm5lbFV0aWxzJztcclxuaW1wb3J0IHsgaXNDbGlwTGlrZUZpbHRlciwgaXNTaG9ydHNWaWRlbywgdHlwZSBDaGFubmVsQ29udGVudEZpbHRlciB9IGZyb20gJy4uL2NoYW5uZWxDb250ZW50RmlsdGVyJztcclxuaW1wb3J0IHsgWU9VVFVCRV9DT0xPUiwgcGxhdGZvcm1BY2NlbnRDb2xvciwgcGxhdGZvcm1BY3RpdmVCb3JkZXIsIHZvZENoZWNrYm94U3R5bGUgfSBmcm9tICcuLi9wbGF0Zm9ybUNvbG9ycyc7XHJcbmltcG9ydCB7IHBsYXRmb3JtQnVsa0Rvd25sb2FkQnRuLCB0eXBlIFBsYXRmb3JtU3R5bGVLZXkgfSBmcm9tICcuLi9wbGF0Zm9ybVN0eWxlcyc7XHJcbmltcG9ydCB7XHJcbiAgY2FuY2VsV2FybVlvdXR1YmVQcmV2aWV3RnVsbCxcclxuICBjaGFubmVsUm93V2FybUtpbmQsXHJcbiAgaW5pdGlhbFByZXZpZXdQcmVmZXJIZWlnaHQsXHJcbiAgbWVhc3VyZVBsYXllckhlaWdodENhcCxcclxuICBzdGFydEVhcmx5UHJldmlld1Nlc3Npb24sXHJcbiAgd2FybVR3aXRjaFZvZFByZXZpZXcsXHJcbiAgd2FybVlvdXR1YmVQcmV2aWV3LFxyXG4gIHdhcm1Zb3V0dWJlUHJldmlld0Z1bGwsXHJcbn0gZnJvbSAnLi4vcHJldmlld1BsYXllclV0aWxzJztcclxuaW1wb3J0IENoYW5uZWxDbGlwVGh1bWIgZnJvbSAnLi4vY29tcG9uZW50cy9DaGFubmVsQ2xpcFRodW1iJztcclxuaW1wb3J0IENoYW5uZWxMaXN0SW5kZXhCYWRnZSBmcm9tICcuLi9jb21wb25lbnRzL0NoYW5uZWxMaXN0SW5kZXhCYWRnZSc7XHJcbmltcG9ydCBQbGF0Zm9ybVZvZEljb24gZnJvbSAnLi4vY29tcG9uZW50cy9QbGF0Zm9ybVZvZEljb24nO1xyXG5pbXBvcnQgdHlwZSB7IENoYW5uZWxQcmV2aWV3QmFkZ2UsIExpc3RlZENoYW5uZWxWaWRlbywgU2F2ZWRDaGFubmVsIH0gZnJvbSAnLi4vdHlwZXMnO1xyXG5cclxuLyoqXHJcbiAqIFRoZSBkZXRhaWwgcGFuZSBvZiBPTkUgc2VsZWN0ZWQgY2hhbm5lbCBpbiB0aGUgQ0hBTk5FTFMgdGFiOiBwbGF0Zm9ybSBjaGlwc1xyXG4gKiAod2l0aCBpbmxpbmUgc2x1ZyBlZGl0aW5nKSwgdGhlIGhpZGRlbi1ieS1maWx0ZXIgY291bnRzLCB0aGUgU0hPVyAvIFJhbmdlIC9cclxuICogU29ydCBmaWx0ZXJzLCB0aGUgbGl2ZSByb3csIHRoZSBWT0Qgcm93cyBhbmQgdGhlIFwiK04gbW9yZVwiIHJldmVhbC5cclxuICpcclxuICogRXh0cmFjdGVkIGZyb20gQXBwLnRzeCAocmVwb3J0Lm1kICM4KSBhcyBhIHByb3BzLWZpcnN0IGNvbXBvbmVudDogZXZlcnlcclxuICogaW5wdXQgYXJyaXZlcyBhcyBhIHByb3AsIGV2ZXJ5IHNpZGUgZWZmZWN0IGxlYXZlcyB0aHJvdWdoIGEgY2FsbGJhY2ssIGFuZCBpdFxyXG4gKiBpbXBvcnRzIG5vdGhpbmcgZnJvbSBBcHAuIGBBcHBgIHJlbmRlcnMgaXQgd2l0aCBhIHNpbmdsZSBlbGVtZW50LlxyXG4gKi9cclxuXHJcbnR5cGUgUGxhdGZvcm1OYW1lID0gJ0tpY2snIHwgJ1R3aXRjaCcgfCAnWW91VHViZSc7XHJcblxyXG4vKiogTGl2ZSBlbnRyeSBhcyB0aGUgYmF0Y2ggL2NoYW5uZWxzL2xpdmUgZW5kcG9pbnQgcmV0dXJucyBpdCAodGhlIHNoYXBlIHRoZVxyXG4gKiAgbGl2ZS1wbGF5ZXIgcG9wdXAgY29uc3VtZXMpLiBLZXB0IHN0cnVjdHVyYWwgc28gdGhlIHBhbmVsIG5ldmVyIHJlYWNoZXNcclxuICogIGludG8gQXBwIGZvciBhIHR5cGUuICovXHJcbmV4cG9ydCBpbnRlcmZhY2UgTGl2ZUVudHJ5IHtcclxuICBwbGF0Zm9ybTogc3RyaW5nO1xyXG4gIGlzX2xpdmU6IGJvb2xlYW47XHJcbiAgdGl0bGU6IHN0cmluZztcclxuICB1cmw6IHN0cmluZztcclxuICBoZWFkZXJzOiBSZWNvcmQ8c3RyaW5nLCBzdHJpbmc+O1xyXG4gIHR5cGU6IHN0cmluZztcclxuICB0aHVtYm5haWxfdXJsPzogc3RyaW5nO1xyXG4gIHZpZXdlcnM/OiBudW1iZXI7XHJcbiAgc3RhcnRlZF9hdD86IHN0cmluZztcclxuICBwcmV2aWV3X3VybD86IHN0cmluZztcclxuICBwcmV2aWV3X2hlaWdodD86IG51bWJlcjtcclxuICBhdWRpb191cmw/OiBzdHJpbmc7XHJcbn1cclxuXHJcbi8qKiBNZXRhZGF0YSBjYXJyaWVkIHN0cmFpZ2h0IGludG8gdGhlIHByZXZpZXcvdHJpbSBwYW5lbCwgc28gYSBsaXN0IGNsaWNrIGRvZXNcclxuICogIG5vdCB3YWl0IGZvciAvYXBpL2luZm8vdmlkZW8uICovXHJcbmV4cG9ydCBpbnRlcmZhY2UgVm9kSW5mb0hpbnQge1xyXG4gIGR1cmF0aW9uU2VjPzogbnVtYmVyO1xyXG4gIHRpdGxlPzogc3RyaW5nO1xyXG4gIHRodW1ibmFpbFVybD86IHN0cmluZyB8IG51bGw7XHJcbiAgY3JlYXRlZEF0Pzogc3RyaW5nIHwgbnVsbDtcclxuICB2aWV3cz86IG51bWJlciB8IG51bGw7XHJcbiAgdmlkZW9JZD86IHN0cmluZztcclxuICBjaGFubmVsPzogc3RyaW5nIHwgbnVsbDtcclxuICBza2lwTmV0d29yaz86IGJvb2xlYW47XHJcbn1cclxuXHJcbmV4cG9ydCBpbnRlcmZhY2UgUGxhdGZvcm1GbGFncyB7XHJcbiAga2ljazogYm9vbGVhbjtcclxuICB0d2l0Y2g6IGJvb2xlYW47XHJcbiAgeW91dHViZTogYm9vbGVhbjtcclxufVxyXG5cclxuaW50ZXJmYWNlIFByb3BzIHtcclxuICAvKiogVGhlIGNoYW5uZWwgdGhpcyBwYW5lIGJlbG9uZ3MgdG8gKHRoZSByb3cncyBvd24gcmVjb3JkKS4gKi9cclxuICBjaGFubmVsOiBTYXZlZENoYW5uZWw7XHJcbiAgLyoqIFRoZSBjdXJyZW50bHkgc2VsZWN0ZWQgY2hhbm5lbCByZWNvcmQgKHNhbWUgb2JqZWN0OyBrZXB0IHNlcGFyYXRlIHNvIHRoZVxyXG4gICAqICBwYW5lbCBkb2VzIG5vdCBoYXZlIHRvIGFzc3VtZSB0aGUgY2FsbGVyJ3Mgc2VsZWN0aW9uIHJ1bGUpLiAqL1xyXG4gIHNlbGVjdGVkQ2hhbm5lbDogU2F2ZWRDaGFubmVsIHwgbnVsbDtcclxuICAvKiogR2xvYmFsIGZpbHRlcnMgYWZ0ZXIgdGhlIHBlci1jaGFubmVsIHNpbmdsZS1wbGF0Zm9ybSBsb2NrLiAqL1xyXG4gIGVmZmVjdGl2ZUZsYWdzOiBQbGF0Zm9ybUZsYWdzO1xyXG4gIGVmZmVjdGl2ZUtpY2tFbmFibGVkOiBib29sZWFuO1xyXG4gIGVmZmVjdGl2ZVR3aXRjaEVuYWJsZWQ6IGJvb2xlYW47XHJcbiAgZWZmZWN0aXZlWW91dHViZUVuYWJsZWQ6IGJvb2xlYW47XHJcbiAgc2V0S2lja0VuYWJsZWQ6IERpc3BhdGNoPFNldFN0YXRlQWN0aW9uPGJvb2xlYW4+PjtcclxuICBzZXRUd2l0Y2hFbmFibGVkOiBEaXNwYXRjaDxTZXRTdGF0ZUFjdGlvbjxib29sZWFuPj47XHJcbiAgc2V0WW91dHViZUVuYWJsZWQ6IERpc3BhdGNoPFNldFN0YXRlQWN0aW9uPGJvb2xlYW4+PjtcclxuICB5b3V0dWJlUGxhdGZvcm1Pbmx5OiBib29sZWFuO1xyXG4gIGNoYW5uZWxDb250ZW50RmlsdGVyOiBDaGFubmVsQ29udGVudEZpbHRlcjtcclxuICBzZXRDaGFubmVsQ29udGVudEZpbHRlcjogRGlzcGF0Y2g8U2V0U3RhdGVBY3Rpb248Q2hhbm5lbENvbnRlbnRGaWx0ZXI+PjtcclxuICBjbGlwUmFuZ2VEYXlzOiBudW1iZXI7XHJcbiAgc2V0Q2xpcFJhbmdlRGF5czogRGlzcGF0Y2g8U2V0U3RhdGVBY3Rpb248bnVtYmVyPj47XHJcbiAgY2xpcFNvcnQ6ICdkYXRlJyB8ICd2aWV3cyc7XHJcbiAgc2V0Q2xpcFNvcnQ6IERpc3BhdGNoPFNldFN0YXRlQWN0aW9uPCdkYXRlJyB8ICd2aWV3cyc+PjtcclxuICBlZGl0aW5nU2x1ZzogeyBjaGFubmVsSWQ6IHN0cmluZzsgcGxhdGZvcm06IFBsYXRmb3JtTmFtZSB9IHwgbnVsbDtcclxuICBlZGl0aW5nU2x1Z1ZhbHVlOiBzdHJpbmc7XHJcbiAgc2V0RWRpdGluZ1NsdWc6IERpc3BhdGNoPFNldFN0YXRlQWN0aW9uPHsgY2hhbm5lbElkOiBzdHJpbmc7IHBsYXRmb3JtOiBQbGF0Zm9ybU5hbWUgfSB8IG51bGw+PjtcclxuICBzZXRFZGl0aW5nU2x1Z1ZhbHVlOiBEaXNwYXRjaDxTZXRTdGF0ZUFjdGlvbjxzdHJpbmc+PjtcclxuICBzdGFydEVkaXRQbGF0Zm9ybVNsdWc6IChjaGFubmVsSWQ6IHN0cmluZywgcGxhdGZvcm06IFBsYXRmb3JtTmFtZSkgPT4gdm9pZDtcclxuICBjb21taXRFZGl0UGxhdGZvcm1TbHVnOiAoKSA9PiB2b2lkO1xyXG4gIGNoYW5uZWxzTG9hZGluZzogYm9vbGVhbjtcclxuICB2aXNpYmxlQ2hhbm5lbFZpZGVvczogTGlzdGVkQ2hhbm5lbFZpZGVvW107XHJcbiAgc2VsZWN0ZWRDaGFubmVsVm9kVXJsczogU2V0PHN0cmluZz47XHJcbiAgc2V0U2VsZWN0ZWRDaGFubmVsVm9kVXJsczogRGlzcGF0Y2g8U2V0U3RhdGVBY3Rpb248U2V0PHN0cmluZz4+PjtcclxuICB0b2dnbGVDaGFubmVsVm9kU2VsZWN0aW9uOiAodm9kVXJsOiBzdHJpbmcpID0+IHZvaWQ7XHJcbiAgb25CdWxrRG93bmxvYWRTZWxlY3RlZDogKCkgPT4gdm9pZDtcclxuICBidWxrRG93bmxvYWRQbGF0Zm9ybTogUGxhdGZvcm1TdHlsZUtleTtcclxuICBidWxrRG93bmxvYWRQbGF0Zm9ybXM6IFNldDxQbGF0Zm9ybVN0eWxlS2V5PjtcclxuICBjYW5FeHBhbmRDaGFubmVsTGlzdDogYm9vbGVhbjtcclxuICBvbkV4cGFuZENoYW5uZWxMaXN0OiAoKSA9PiB2b2lkO1xyXG4gIHNlbGVjdGVkQ2hhbm5lbEZpcnN0TGl2ZUVudHJ5OiBMaXZlRW50cnkgfCBudWxsO1xyXG4gIHNlbGVjdGVkQ2hhbm5lbExpdmVFbnRyaWVzOiBMaXZlRW50cnlbXTtcclxuICBvbk9wZW5MaXZlOiAoXHJcbiAgICBlbnRyeTogTGl2ZUVudHJ5LFxyXG4gICAgZW50cmllczogTGl2ZUVudHJ5W10sXHJcbiAgICBjaGFubmVsTmFtZT86IHN0cmluZyxcclxuICAgIGNoYW5uZWw/OiBTYXZlZENoYW5uZWwgfCBudWxsLFxyXG4gICkgPT4gdm9pZDtcclxuICBvblByZWZldGNoTGl2ZTogKGVudHJ5OiBMaXZlRW50cnkpID0+IHZvaWQ7XHJcbiAgb25TZWxlY3RWb2Q6ICh2b2RVcmw6IHN0cmluZywgYmFkZ2U/OiBDaGFubmVsUHJldmlld0JhZGdlLCBoaW50PzogVm9kSW5mb0hpbnQpID0+IHZvaWQ7XHJcbiAgb25PcGVuRXhwbG9yZTogKHZpZGVvOiBMaXN0ZWRDaGFubmVsVmlkZW8pID0+IHZvaWQ7XHJcbiAgZnJhbWVNb2RlOiBib29sZWFuO1xyXG4gIHVybDogc3RyaW5nO1xyXG59XHJcblxyXG5leHBvcnQgZGVmYXVsdCBmdW5jdGlvbiBTZWxlY3RlZENoYW5uZWxQYW5lbCh7XHJcbiAgY2hhbm5lbDogY2gsXHJcbiAgc2VsZWN0ZWRDaGFubmVsLFxyXG4gIGVmZmVjdGl2ZUZsYWdzLFxyXG4gIGVmZmVjdGl2ZUtpY2tFbmFibGVkLFxyXG4gIGVmZmVjdGl2ZVR3aXRjaEVuYWJsZWQsXHJcbiAgZWZmZWN0aXZlWW91dHViZUVuYWJsZWQsXHJcbiAgc2V0S2lja0VuYWJsZWQsXHJcbiAgc2V0VHdpdGNoRW5hYmxlZCxcclxuICBzZXRZb3V0dWJlRW5hYmxlZCxcclxuICB5b3V0dWJlUGxhdGZvcm1Pbmx5LFxyXG4gIGNoYW5uZWxDb250ZW50RmlsdGVyLFxyXG4gIHNldENoYW5uZWxDb250ZW50RmlsdGVyLFxyXG4gIGNsaXBSYW5nZURheXMsXHJcbiAgc2V0Q2xpcFJhbmdlRGF5cyxcclxuICBjbGlwU29ydCxcclxuICBzZXRDbGlwU29ydCxcclxuICBlZGl0aW5nU2x1ZyxcclxuICBlZGl0aW5nU2x1Z1ZhbHVlLFxyXG4gIHNldEVkaXRpbmdTbHVnLFxyXG4gIHNldEVkaXRpbmdTbHVnVmFsdWUsXHJcbiAgc3RhcnRFZGl0UGxhdGZvcm1TbHVnLFxyXG4gIGNvbW1pdEVkaXRQbGF0Zm9ybVNsdWcsXHJcbiAgY2hhbm5lbHNMb2FkaW5nLFxyXG4gIHZpc2libGVDaGFubmVsVmlkZW9zLFxyXG4gIHNlbGVjdGVkQ2hhbm5lbFZvZFVybHMsXHJcbiAgc2V0U2VsZWN0ZWRDaGFubmVsVm9kVXJscyxcclxuICB0b2dnbGVDaGFubmVsVm9kU2VsZWN0aW9uLFxyXG4gIG9uQnVsa0Rvd25sb2FkU2VsZWN0ZWQ6IGhhbmRsZUJ1bGtEb3dubG9hZENoYW5uZWxWb2RzLFxyXG4gIGJ1bGtEb3dubG9hZFBsYXRmb3JtLFxyXG4gIGJ1bGtEb3dubG9hZFBsYXRmb3JtcyxcclxuICBjYW5FeHBhbmRDaGFubmVsTGlzdCxcclxuICBvbkV4cGFuZENoYW5uZWxMaXN0OiBoYW5kbGVFeHBhbmRDaGFubmVsTGlzdCxcclxuICBzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeSxcclxuICBzZWxlY3RlZENoYW5uZWxMaXZlRW50cmllcyxcclxuICBvbk9wZW5MaXZlOiBvcGVuTGl2ZVByZXZpZXcsXHJcbiAgb25QcmVmZXRjaExpdmU6IHByZWZldGNoTGl2ZVNlc3Npb24sXHJcbiAgb25TZWxlY3RWb2Q6IHNlbGVjdFZvZCxcclxuICBvbk9wZW5FeHBsb3JlOiBvcGVuRXhwbG9yZVBsYXllcixcclxuICBmcmFtZU1vZGUsXHJcbiAgdXJsLFxyXG59OiBQcm9wcykge1xyXG4gIGNvbnN0IHsgdCB9ID0gdXNlSTE4bigpO1xyXG5cclxuICByZXR1cm4gKFxyXG4gICAgPGRpdiBjbGFzc05hbWU9XCJmbGV4IGZsZXgtY29sIGdhcC0yIG1sLTEgcGwtMiBib3JkZXItbC0yIGJvcmRlci16aW5jLTcwMCBweS0xIG1pbi13LTBcIj5cclxuICAgICAgeygoKSA9PiB7XHJcbiAgICAgICAgY29uc3QgcGxhdGZvcm1GaWx0ZXJzT24gPSBOdW1iZXIoZWZmZWN0aXZlS2lja0VuYWJsZWQpICsgTnVtYmVyKGVmZmVjdGl2ZVR3aXRjaEVuYWJsZWQpICsgTnVtYmVyKGVmZmVjdGl2ZVlvdXR1YmVFbmFibGVkKTtcclxuICAgICAgICAvLyBQZXItY2hhbm5lbCBsb2NrOiBhIGNoYW5uZWwgd2hvc2Ugb25seSBwbGF0Zm9ybSBpcyBlbmFibGVkIG11c3Qga2VlcCBpdCBvbixcclxuICAgICAgICAvLyBvdGhlcndpc2UgdGhlIGNoaXAgdG9nZ2xlICh3aGljaCBpcyBnbG9iYWwpIGVtcHRpZXMgdGhpcyBjaGFubmVsJ3Mgdmlldy5cclxuICAgICAgICBjb25zdCBjaGFubmVsUGxhdGZvcm1zT24gPSAoWydLaWNrJywgJ1R3aXRjaCcsICdZb3VUdWJlJ10gYXMgY29uc3QpLmZpbHRlcigocCkgPT4ge1xyXG4gICAgICAgICAgY29uc3QgcyA9IHAgPT09ICdLaWNrJyA/IGNoLmtpY2tTbHVnIDogcCA9PT0gJ1R3aXRjaCcgPyBjaC50d2l0Y2hTbHVnIDogY2gueW91dHViZVNsdWc7XHJcbiAgICAgICAgICBjb25zdCBvbiA9IHAgPT09ICdLaWNrJyA/IGVmZmVjdGl2ZUtpY2tFbmFibGVkIDogcCA9PT0gJ1R3aXRjaCcgPyBlZmZlY3RpdmVUd2l0Y2hFbmFibGVkIDogZWZmZWN0aXZlWW91dHViZUVuYWJsZWQ7XHJcbiAgICAgICAgICByZXR1cm4gQm9vbGVhbihzPy50cmltKCkpICYmIG9uO1xyXG4gICAgICAgIH0pLmxlbmd0aDtcclxuICAgICAgICBjb25zdCBjaGlwTG9ja2VkID0gKGVuYWJsZWQ6IGJvb2xlYW4pID0+IGVuYWJsZWQgJiYgKHBsYXRmb3JtRmlsdGVyc09uIDw9IDEgfHwgY2hhbm5lbFBsYXRmb3Jtc09uIDw9IDEpO1xyXG4gICAgICAgIHJldHVybiAoXHJcbiAgICAgIDxkaXYgY2xhc3NOYW1lPVwiZmxleCBmbGV4LWNvbCBnYXAtMS41IG1pbi13LTAgdy1mdWxsXCI+XHJcbiAgICAgIDxkaXYgY2xhc3NOYW1lPVwiZmxleCBmbGV4LXdyYXAgaXRlbXMtY2VudGVyIGdhcC0xLjUgbWluLXctMFwiPlxyXG4gICAgICAgIHsoWydLaWNrJywgJ1R3aXRjaCcsICdZb3VUdWJlJ10gYXMgY29uc3QpLm1hcCgocGxhdGZvcm0pID0+IHtcclxuICAgICAgICAgIGNvbnN0IHNsdWcgPSBwbGF0Zm9ybSA9PT0gJ0tpY2snXHJcbiAgICAgICAgICAgID8gY2gua2lja1NsdWdcclxuICAgICAgICAgICAgOiBwbGF0Zm9ybSA9PT0gJ1R3aXRjaCdcclxuICAgICAgICAgICAgICA/IGNoLnR3aXRjaFNsdWdcclxuICAgICAgICAgICAgICA6IGNoLnlvdXR1YmVTbHVnO1xyXG4gICAgICAgICAgaWYgKCFzbHVnPy50cmltKCkpIHJldHVybiBudWxsO1xyXG4gICAgICAgICAgY29uc3QgZW5hYmxlZCA9IHBsYXRmb3JtID09PSAnS2ljaydcclxuICAgICAgICAgICAgPyBlZmZlY3RpdmVLaWNrRW5hYmxlZFxyXG4gICAgICAgICAgICA6IHBsYXRmb3JtID09PSAnVHdpdGNoJ1xyXG4gICAgICAgICAgICAgID8gZWZmZWN0aXZlVHdpdGNoRW5hYmxlZFxyXG4gICAgICAgICAgICAgIDogZWZmZWN0aXZlWW91dHViZUVuYWJsZWQ7XHJcbiAgICAgICAgICBjb25zdCBjb2xvciA9IHBsYXRmb3JtID09PSAnS2ljaydcclxuICAgICAgICAgICAgPyAnIzUzZmMxOCdcclxuICAgICAgICAgICAgOiBwbGF0Zm9ybSA9PT0gJ1R3aXRjaCdcclxuICAgICAgICAgICAgICA/ICcjOTE0NkZGJ1xyXG4gICAgICAgICAgICAgIDogWU9VVFVCRV9DT0xPUjtcclxuICAgICAgICAgIGNvbnN0IHNldEVuYWJsZWQgPSBwbGF0Zm9ybSA9PT0gJ0tpY2snXHJcbiAgICAgICAgICAgID8gc2V0S2lja0VuYWJsZWRcclxuICAgICAgICAgICAgOiBwbGF0Zm9ybSA9PT0gJ1R3aXRjaCdcclxuICAgICAgICAgICAgICA/IHNldFR3aXRjaEVuYWJsZWRcclxuICAgICAgICAgICAgICA6IHNldFlvdXR1YmVFbmFibGVkO1xyXG4gICAgICAgICAgY29uc3QgbG9hZGluZyA9IGNoYW5uZWxzTG9hZGluZztcclxuICAgICAgICAgIGNvbnN0IGVkaXRpbmcgPSBlZGl0aW5nU2x1Zz8uY2hhbm5lbElkID09PSBjaC5pZCAmJiBlZGl0aW5nU2x1Zy5wbGF0Zm9ybSA9PT0gcGxhdGZvcm07XHJcbiAgICAgICAgICByZXR1cm4gKFxyXG4gICAgICAgICAgICA8ZGl2IGtleT17cGxhdGZvcm19IGNsYXNzTmFtZT1cImdyb3VwIHJlbGF0aXZlIGZsZXggaXRlbXMtY2VudGVyIHNocmluay0wXCI+XHJcbiAgICAgICAgICAgICAge2VkaXRpbmcgPyAoXHJcbiAgICAgICAgICAgICAgICA8aW5wdXQgdHlwZT1cInRleHRcIiB2YWx1ZT17ZWRpdGluZ1NsdWdWYWx1ZX1cclxuICAgICAgICAgICAgICAgICAgb25DaGFuZ2U9eyhlKSA9PiBzZXRFZGl0aW5nU2x1Z1ZhbHVlKGUudGFyZ2V0LnZhbHVlKX1cclxuICAgICAgICAgICAgICAgICAgb25LZXlEb3duPXsoZSkgPT4ge1xyXG4gICAgICAgICAgICAgICAgICAgIGlmIChlLmtleSA9PT0gJ0VudGVyJykgY29tbWl0RWRpdFBsYXRmb3JtU2x1ZygpO1xyXG4gICAgICAgICAgICAgICAgICAgIGlmIChlLmtleSA9PT0gJ0VzY2FwZScpIHNldEVkaXRpbmdTbHVnKG51bGwpO1xyXG4gICAgICAgICAgICAgICAgICB9fVxyXG4gICAgICAgICAgICAgICAgICBvbkJsdXI9e2NvbW1pdEVkaXRQbGF0Zm9ybVNsdWd9XHJcbiAgICAgICAgICAgICAgICAgIGF1dG9Gb2N1c1xyXG4gICAgICAgICAgICAgICAgICBjbGFzc05hbWU9XCJ3LTI4IGJnLXppbmMtOTUwIGJvcmRlciB0ZXh0LXdoaXRlIGZvbnQtbW9ubyB0ZXh0LVsxMHB4XSBweC0xLjUgcHktMC41IGZvY3VzOm91dGxpbmUtbm9uZVwiXHJcbiAgICAgICAgICAgICAgICAgIHN0eWxlPXt7IGJvcmRlckNvbG9yOiBjb2xvciB9fSAvPlxyXG4gICAgICAgICAgICAgICkgOiAoXHJcbiAgICAgICAgICAgICAgICA8ZGl2XHJcbiAgICAgICAgICAgICAgICAgIHJvbGU9XCJidXR0b25cIlxyXG4gICAgICAgICAgICAgICAgICB0YWJJbmRleD17MH1cclxuICAgICAgICAgICAgICAgICAgb25DbGljaz17KCkgPT4ge1xyXG4gICAgICAgICAgICAgICAgICAgIGlmIChjaGlwTG9ja2VkKGVuYWJsZWQpKSByZXR1cm47XHJcbiAgICAgICAgICAgICAgICAgICAgc2V0RW5hYmxlZCgodikgPT4gIXYpO1xyXG4gICAgICAgICAgICAgICAgICB9fVxyXG4gICAgICAgICAgICAgICAgICBvbktleURvd249eyhlKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgICAgaWYgKGUua2V5ID09PSAnRW50ZXInIHx8IGUua2V5ID09PSAnICcpIHtcclxuICAgICAgICAgICAgICAgICAgICAgIGUucHJldmVudERlZmF1bHQoKTtcclxuICAgICAgICAgICAgICAgICAgICAgIGlmIChjaGlwTG9ja2VkKGVuYWJsZWQpKSByZXR1cm47XHJcbiAgICAgICAgICAgICAgICAgICAgICBzZXRFbmFibGVkKCh2KSA9PiAhdik7XHJcbiAgICAgICAgICAgICAgICAgICAgfVxyXG4gICAgICAgICAgICAgICAgICB9fVxyXG4gICAgICAgICAgICAgICAgICB0aXRsZT17Y2hpcExvY2tlZChlbmFibGVkKSA/IHQoJ0F0IGxlYXN0IG9uZSBwbGF0Zm9ybSBmaWx0ZXIgbXVzdCBzdGF5IG9uJykgOiB1bmRlZmluZWR9XHJcbiAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT17YGZsZXggaXRlbXMtY2VudGVyIGdhcC0xIHB4LTIgcHktMC41IGJvcmRlciBmb250LW1vbm8gdGV4dC1bMTBweF0gdXBwZXJjYXNlIGZvbnQtYm9sZCBjdXJzb3ItcG9pbnRlciBzZWxlY3Qtbm9uZSAke1xyXG4gICAgICAgICAgICAgICAgICAgIGVuYWJsZWQgPyAnJyA6ICdvcGFjaXR5LTQwJ1xyXG4gICAgICAgICAgICAgICAgICB9YH1cclxuICAgICAgICAgICAgICAgICAgc3R5bGU9e2VuYWJsZWQgPyB7IGJvcmRlckNvbG9yOiBjb2xvciwgY29sb3IgfSA6IHsgYm9yZGVyQ29sb3I6ICcjM2YzZjQ2JyB9fVxyXG4gICAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAgICA8aW5wdXQgdHlwZT1cImNoZWNrYm94XCIgY2hlY2tlZD17ZW5hYmxlZH0gcmVhZE9ubHkgdGFiSW5kZXg9ey0xfVxyXG4gICAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cInZvZC1jYi1zbSBwb2ludGVyLWV2ZW50cy1ub25lXCIgc3R5bGU9e3ZvZENoZWNrYm94U3R5bGUoY29sb3IpfSAvPlxyXG4gICAgICAgICAgICAgICAgICA8c3Bhbj57cGxhdGZvcm19PC9zcGFuPlxyXG4gICAgICAgICAgICAgICAgICA8c3BhbiBjbGFzc05hbWU9XCJ0ZXh0LXppbmMtNTAwIG5vcm1hbC1jYXNlIGZvbnQtbm9ybWFsXCI+e3NsdWd9PC9zcGFuPlxyXG4gICAgICAgICAgICAgICAgICA8c3BhbiBjbGFzc05hbWU9XCJpbmxpbmUtZmxleCB3LTMgaC0zIHNocmluay0wIGl0ZW1zLWNlbnRlciBqdXN0aWZ5LWNlbnRlclwiPlxyXG4gICAgICAgICAgICAgICAgICAgIHtsb2FkaW5nID8gPExvYWRlcjIgc2l6ZT17OX0gY2xhc3NOYW1lPVwiYW5pbWF0ZS1zcGluXCIgLz4gOiBudWxsfVxyXG4gICAgICAgICAgICAgICAgICA8L3NwYW4+XHJcbiAgICAgICAgICAgICAgICA8L2Rpdj5cclxuICAgICAgICAgICAgICApfVxyXG4gICAgICAgICAgICAgIHshZWRpdGluZyAmJiAoXHJcbiAgICAgICAgICAgICAgICA8YnV0dG9uIHR5cGU9XCJidXR0b25cIiB0aXRsZT17YEVkaXQgJHtwbGF0Zm9ybX0gbmFtZWB9XHJcbiAgICAgICAgICAgICAgICAgIG9uQ2xpY2s9eyhlKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgICAgZS5zdG9wUHJvcGFnYXRpb24oKTtcclxuICAgICAgICAgICAgICAgICAgICBzdGFydEVkaXRQbGF0Zm9ybVNsdWcoY2guaWQsIHBsYXRmb3JtKTtcclxuICAgICAgICAgICAgICAgICAgfX1cclxuICAgICAgICAgICAgICAgICAgY2xhc3NOYW1lPVwiYWJzb2x1dGUgLXRvcC0xIC1yaWdodC0xIG9wYWNpdHktMCBncm91cC1ob3ZlcjpvcGFjaXR5LTEwMCBwLTAuNSBiZy16aW5jLTkwMCBib3JkZXIgcm91bmRlZC1zbVwiXHJcbiAgICAgICAgICAgICAgICAgIHN0eWxlPXt7IGJvcmRlckNvbG9yOiBjb2xvciwgY29sb3IgfX0+XHJcbiAgICAgICAgICAgICAgICAgIDxQZW5jaWwgc2l6ZT17OX0gLz5cclxuICAgICAgICAgICAgICAgIDwvYnV0dG9uPlxyXG4gICAgICAgICAgICAgICl9XHJcbiAgICAgICAgICAgIDwvZGl2PlxyXG4gICAgICAgICAgKTtcclxuICAgICAgICB9KX1cclxuICAgICAgPC9kaXY+XHJcbiAgICAgIHsoKCkgPT4ge1xyXG4gICAgICAgIC8vIEdhcCAyOiBjYWNoZWQgcm93cyBkcm9wcGVkIGJ5IGFuIE9GRiBwbGF0Zm9ybSBmaWx0ZXJcclxuICAgICAgICAvLyB3ZXJlIGludmlzaWJsZSB3aXRoIG5vIGV4cGxhbmF0aW9uIChcInplcm8gS2ljayBWT0RzXCJcclxuICAgICAgICAvLyB3aGlsZSA0OCBzYXQgaW4gdGhlIGNhY2hlKS4gTmFtZSB0aGUgY291bnQgYW5kIG9mZmVyXHJcbiAgICAgICAgLy8gdGhlIG9uZS1jbGljayBmaXggKHR1cm4gdGhhdCBmaWx0ZXIgb24pLlxyXG4gICAgICAgIGNvbnN0IGhpZGRlbiA9IGhpZGRlblBsYXRmb3JtQ291bnRzKHNlbGVjdGVkQ2hhbm5lbCwgZWZmZWN0aXZlRmxhZ3MsIGNoYW5uZWxDb250ZW50RmlsdGVyKTtcclxuICAgICAgICBpZiAoaGlkZGVuLmxlbmd0aCA9PT0gMCkgcmV0dXJuIG51bGw7XHJcbiAgICAgICAgcmV0dXJuIChcclxuICAgICAgICAgIDxkaXYgY2xhc3NOYW1lPVwiZmxleCBmbGV4LXdyYXAgaXRlbXMtY2VudGVyIGdhcC14LTIgZ2FwLXktMC41IGZvbnQtbW9ubyB0ZXh0LVs5cHhdIHRleHQtemluYy01MDBcIj5cclxuICAgICAgICAgICAge2hpZGRlbi5tYXAoKHsgcGxhdGZvcm0sIGNvdW50IH0pID0+IChcclxuICAgICAgICAgICAgICA8YnV0dG9uXHJcbiAgICAgICAgICAgICAgICBrZXk9e3BsYXRmb3JtfVxyXG4gICAgICAgICAgICAgICAgdHlwZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgICAgICBvbkNsaWNrPXsoKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgIGlmIChwbGF0Zm9ybSA9PT0gJ0tpY2snKSBzZXRLaWNrRW5hYmxlZCh0cnVlKTtcclxuICAgICAgICAgICAgICAgICAgZWxzZSBpZiAocGxhdGZvcm0gPT09ICdUd2l0Y2gnKSBzZXRUd2l0Y2hFbmFibGVkKHRydWUpO1xyXG4gICAgICAgICAgICAgICAgICBlbHNlIHNldFlvdXR1YmVFbmFibGVkKHRydWUpO1xyXG4gICAgICAgICAgICAgICAgfX1cclxuICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cInVuZGVybGluZSBkZWNvcmF0aW9uLWRvdHRlZCB1bmRlcmxpbmUtb2Zmc2V0LTIgaG92ZXI6dGV4dC16aW5jLTMwMFwiXHJcbiAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAge3QoJ3twbGF0Zm9ybX06IHtufSBoaWRkZW4gYnkgZmlsdGVyIOKAlCBzaG93JywgeyBwbGF0Zm9ybSwgbjogY291bnQgfSl9XHJcbiAgICAgICAgICAgICAgPC9idXR0b24+XHJcbiAgICAgICAgICAgICkpfVxyXG4gICAgICAgICAgPC9kaXY+XHJcbiAgICAgICAgKTtcclxuICAgICAgfSkoKX1cclxuICAgICAgPGRpdiBjbGFzc05hbWU9XCJmbGV4IGZsZXgtd3JhcCBpdGVtcy1jZW50ZXIgZ2FwLTEuNSBmb250LW1vbm8gdGV4dC1bMTBweF0gdXBwZXJjYXNlIHctZnVsbCBtaW4tdy0wIHB0LTAuNVwiPlxyXG4gICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cInRleHQtemluYy01MDAgc2hyaW5rLTBcIj5TaG93Ojwvc3Bhbj5cclxuICAgICAgICA8YnV0dG9uXHJcbiAgICAgICAgICB0eXBlPVwiYnV0dG9uXCJcclxuICAgICAgICAgIG9uQ2xpY2s9eygpID0+IHNldENoYW5uZWxDb250ZW50RmlsdGVyKCd2b2RzJyl9XHJcbiAgICAgICAgICBjbGFzc05hbWU9e2BweC0yIHB5LTAuNSBib3JkZXIgZm9udC1ib2xkICR7XHJcbiAgICAgICAgICAgIGNoYW5uZWxDb250ZW50RmlsdGVyID09PSAndm9kcydcclxuICAgICAgICAgICAgICA/ICdib3JkZXItd2hpdGUgdGV4dC13aGl0ZSBiZy16aW5jLTkwMCdcclxuICAgICAgICAgICAgICA6ICdib3JkZXItemluYy03MDAgdGV4dC16aW5jLTUwMCBob3Zlcjp0ZXh0LXdoaXRlJ1xyXG4gICAgICAgICAgfWB9XHJcbiAgICAgICAgPlxyXG4gICAgICAgICAge3lvdXR1YmVQbGF0Zm9ybU9ubHkgPyB0KCdWaWRlb3MnKSA6IHQoJ1ZPRHMnKX1cclxuICAgICAgICA8L2J1dHRvbj5cclxuICAgICAgICA8YnV0dG9uXHJcbiAgICAgICAgICB0eXBlPVwiYnV0dG9uXCJcclxuICAgICAgICAgIG9uQ2xpY2s9eygpID0+IHNldENoYW5uZWxDb250ZW50RmlsdGVyKCdzaG9ydHMnKX1cclxuICAgICAgICAgIGNsYXNzTmFtZT17YHB4LTIgcHktMC41IGJvcmRlciBmb250LWJvbGQgJHtcclxuICAgICAgICAgICAgY2hhbm5lbENvbnRlbnRGaWx0ZXIgPT09ICdzaG9ydHMnXHJcbiAgICAgICAgICAgICAgPyAnYm9yZGVyLXdoaXRlIHRleHQtd2hpdGUgYmctemluYy05MDAnXHJcbiAgICAgICAgICAgICAgOiAnYm9yZGVyLXppbmMtNzAwIHRleHQtemluYy01MDAgaG92ZXI6dGV4dC13aGl0ZSdcclxuICAgICAgICAgIH1gfVxyXG4gICAgICAgID5cclxuICAgICAgICAgIHt0KCdTaG9ydHMnKX1cclxuICAgICAgICA8L2J1dHRvbj5cclxuICAgICAgICA8YnV0dG9uXHJcbiAgICAgICAgICB0eXBlPVwiYnV0dG9uXCJcclxuICAgICAgICAgIG9uQ2xpY2s9eygpID0+IHNldENoYW5uZWxDb250ZW50RmlsdGVyKCdjbGlwcycpfVxyXG4gICAgICAgICAgY2xhc3NOYW1lPXtgcHgtMiBweS0wLjUgYm9yZGVyIGZvbnQtYm9sZCAke1xyXG4gICAgICAgICAgICBjaGFubmVsQ29udGVudEZpbHRlciA9PT0gJ2NsaXBzJ1xyXG4gICAgICAgICAgICAgID8gJ2JvcmRlci13aGl0ZSB0ZXh0LXdoaXRlIGJnLXppbmMtOTAwJ1xyXG4gICAgICAgICAgICAgIDogJ2JvcmRlci16aW5jLTcwMCB0ZXh0LXppbmMtNTAwIGhvdmVyOnRleHQtd2hpdGUnXHJcbiAgICAgICAgICB9YH1cclxuICAgICAgICA+XHJcbiAgICAgICAgICB7dCgnQ2xpcHMnKX1cclxuICAgICAgICA8L2J1dHRvbj5cclxuICAgICAgICB7eW91dHViZVBsYXRmb3JtT25seSAmJiAoXHJcbiAgICAgICAgICA8YnV0dG9uXHJcbiAgICAgICAgICAgIHR5cGU9XCJidXR0b25cIlxyXG4gICAgICAgICAgICBvbkNsaWNrPXsoKSA9PiBzZXRDaGFubmVsQ29udGVudEZpbHRlcignc3RyZWFtcycpfVxyXG4gICAgICAgICAgICBjbGFzc05hbWU9e2BweC0yIHB5LTAuNSBib3JkZXIgZm9udC1ib2xkICR7XHJcbiAgICAgICAgICAgICAgY2hhbm5lbENvbnRlbnRGaWx0ZXIgPT09ICdzdHJlYW1zJ1xyXG4gICAgICAgICAgICAgICAgPyAnYm9yZGVyLXdoaXRlIHRleHQtd2hpdGUgYmctemluYy05MDAnXHJcbiAgICAgICAgICAgICAgICA6ICdib3JkZXItemluYy03MDAgdGV4dC16aW5jLTUwMCBob3Zlcjp0ZXh0LXdoaXRlJ1xyXG4gICAgICAgICAgICB9YH1cclxuICAgICAgICAgID5cclxuICAgICAgICAgICAgVk9Ec1xyXG4gICAgICAgICAgPC9idXR0b24+XHJcbiAgICAgICAgKX1cclxuICAgICAgPC9kaXY+XHJcbiAgICAgIHtjaGFubmVsQ29udGVudEZpbHRlciA9PT0gJ2NsaXBzJyAmJiAheW91dHViZVBsYXRmb3JtT25seSAmJiAoXHJcbiAgICAgICAgPGRpdiBjbGFzc05hbWU9XCJmbGV4IGZsZXgtd3JhcCBpdGVtcy1jZW50ZXIgZ2FwLTEgZm9udC1tb25vIHRleHQtWzlweF0gdXBwZXJjYXNlIHctZnVsbCBtaW4tdy0wIHB0LTAuNVwiPlxyXG4gICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwidGV4dC16aW5jLTUwMCBzaHJpbmstMCBtci0xXCI+e3QoJ1JhbmdlOicpfTwvc3Bhbj5cclxuICAgICAgICAgIHsoW1xyXG4gICAgICAgICAgICB7IGxhYmVsOiB0KCdUb2RheScpLCBkYXlzOiAxIH0sXHJcbiAgICAgICAgICAgIHsgbGFiZWw6ICcx4oCTN2QnLCBkYXlzOiA3IH0sXHJcbiAgICAgICAgICAgIHsgbGFiZWw6ICc34oCTMTRkJywgZGF5czogMTQgfSxcclxuICAgICAgICAgICAgeyBsYWJlbDogJzE0ZOKAkzFtbycsIGRheXM6IDMwIH0sXHJcbiAgICAgICAgICAgIHsgbGFiZWw6ICcx4oCTNm1vJywgZGF5czogMTgwIH0sXHJcbiAgICAgICAgICAgIHsgbGFiZWw6ICc2bW/igJMxeScsIGRheXM6IDM2NSB9LFxyXG4gICAgICAgICAgICB7IGxhYmVsOiAnQWxsJywgZGF5czogMCB9LFxyXG4gICAgICAgICAgXSBhcyBjb25zdCkubWFwKChyKSA9PiAoXHJcbiAgICAgICAgICAgIDxidXR0b25cclxuICAgICAgICAgICAgICBrZXk9e3IubGFiZWx9XHJcbiAgICAgICAgICAgICAgdHlwZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgICAgb25DbGljaz17KCkgPT4gc2V0Q2xpcFJhbmdlRGF5cyhyLmRheXMpfVxyXG4gICAgICAgICAgICAgIGNsYXNzTmFtZT17YHB4LTEuNSBweS0wLjUgYm9yZGVyICR7XHJcbiAgICAgICAgICAgICAgICBjbGlwUmFuZ2VEYXlzID09PSByLmRheXNcclxuICAgICAgICAgICAgICAgICAgPyAnYm9yZGVyLXdoaXRlIHRleHQtd2hpdGUgYmctemluYy05MDAnXHJcbiAgICAgICAgICAgICAgICAgIDogJ2JvcmRlci16aW5jLTcwMCB0ZXh0LXppbmMtNTAwIGhvdmVyOnRleHQtd2hpdGUnXHJcbiAgICAgICAgICAgICAgfWB9XHJcbiAgICAgICAgICAgID5cclxuICAgICAgICAgICAgICB7ci5sYWJlbH1cclxuICAgICAgICAgICAgPC9idXR0b24+XHJcbiAgICAgICAgICApKX1cclxuICAgICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cInRleHQtemluYy01MDAgc2hyaW5rLTAgbWwtMiBtci0xXCI+e3QoJ1NvcnQ6Jyl9PC9zcGFuPlxyXG4gICAgICAgICAgPGJ1dHRvblxyXG4gICAgICAgICAgICB0eXBlPVwiYnV0dG9uXCJcclxuICAgICAgICAgICAgb25DbGljaz17KCkgPT4gc2V0Q2xpcFNvcnQoJ2RhdGUnKX1cclxuICAgICAgICAgICAgY2xhc3NOYW1lPXtgcHgtMS41IHB5LTAuNSBib3JkZXIgJHtcclxuICAgICAgICAgICAgICBjbGlwU29ydCA9PT0gJ2RhdGUnXHJcbiAgICAgICAgICAgICAgICA/ICdib3JkZXItd2hpdGUgdGV4dC13aGl0ZSBiZy16aW5jLTkwMCdcclxuICAgICAgICAgICAgICAgIDogJ2JvcmRlci16aW5jLTcwMCB0ZXh0LXppbmMtNTAwIGhvdmVyOnRleHQtd2hpdGUnXHJcbiAgICAgICAgICAgIH1gfVxyXG4gICAgICAgICAgPlxyXG4gICAgICAgICAgICB7dCgnTmV3ZXN0Jyl9XHJcbiAgICAgICAgICA8L2J1dHRvbj5cclxuICAgICAgICAgIDxidXR0b25cclxuICAgICAgICAgICAgdHlwZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgIG9uQ2xpY2s9eygpID0+IHNldENsaXBTb3J0KCd2aWV3cycpfVxyXG4gICAgICAgICAgICBjbGFzc05hbWU9e2BweC0xLjUgcHktMC41IGJvcmRlciAke1xyXG4gICAgICAgICAgICAgIGNsaXBTb3J0ID09PSAndmlld3MnXHJcbiAgICAgICAgICAgICAgICA/ICdib3JkZXItd2hpdGUgdGV4dC13aGl0ZSBiZy16aW5jLTkwMCdcclxuICAgICAgICAgICAgICAgIDogJ2JvcmRlci16aW5jLTcwMCB0ZXh0LXppbmMtNTAwIGhvdmVyOnRleHQtd2hpdGUnXHJcbiAgICAgICAgICAgIH1gfVxyXG4gICAgICAgICAgPlxyXG4gICAgICAgICAgICB7dCgnTW9zdCBWaWV3cycpfVxyXG4gICAgICAgICAgPC9idXR0b24+XHJcbiAgICAgICAgPC9kaXY+XHJcbiAgICAgICl9XHJcbiAgICAgIDwvZGl2PlxyXG4gICAgICAgICk7XHJcbiAgICAgIH0pKCl9XHJcbiAgICAgIHtjaGFubmVsc0xvYWRpbmcgJiYgdmlzaWJsZUNoYW5uZWxWaWRlb3MubGVuZ3RoID09PSAwID8gKFxyXG4gICAgICAgIDxkaXYgY2xhc3NOYW1lPVwiZmxleCBqdXN0aWZ5LWNlbnRlciBweS00IHRleHQtemluYy01MDBcIj5cclxuICAgICAgICAgIDxMb2FkZXIyIHNpemU9ezE4fSBjbGFzc05hbWU9XCJhbmltYXRlLXNwaW5cIiAvPlxyXG4gICAgICAgIDwvZGl2PlxyXG4gICAgICApIDogdmlzaWJsZUNoYW5uZWxWaWRlb3MubGVuZ3RoID09PSAwID8gKFxyXG4gICAgICAgIDw+XHJcbiAgICAgICAgICB7c2VsZWN0ZWRDaGFubmVsRmlyc3RMaXZlRW50cnkgJiYgKFxyXG4gICAgICAgICAgICA8ZGl2XHJcbiAgICAgICAgICAgICAgcm9sZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgICAgdGFiSW5kZXg9ezB9XHJcbiAgICAgICAgICAgICAgb25DbGljaz17KCkgPT4gdm9pZCBvcGVuTGl2ZVByZXZpZXcoc2VsZWN0ZWRDaGFubmVsRmlyc3RMaXZlRW50cnksIHNlbGVjdGVkQ2hhbm5lbExpdmVFbnRyaWVzLCBzZWxlY3RlZENoYW5uZWw/LmRpc3BsYXlOYW1lLCBzZWxlY3RlZENoYW5uZWwpfVxyXG4gICAgICAgICAgICAgIG9uS2V5RG93bj17KGUpID0+IHsgaWYgKGUua2V5ID09PSAnRW50ZXInIHx8IGUua2V5ID09PSAnICcpIHsgZS5wcmV2ZW50RGVmYXVsdCgpOyB2b2lkIG9wZW5MaXZlUHJldmlldyhzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeSwgc2VsZWN0ZWRDaGFubmVsTGl2ZUVudHJpZXMpOyB9IH19XHJcbiAgICAgICAgICAgICAgb25Nb3VzZUVudGVyPXsoKSA9PiB2b2lkIHByZWZldGNoTGl2ZVNlc3Npb24oc2VsZWN0ZWRDaGFubmVsRmlyc3RMaXZlRW50cnkpfVxyXG4gICAgICAgICAgICAgIGNsYXNzTmFtZT1cImZsZXggaXRlbXMtY2VudGVyIGdhcC0xLjUgcHgtMS41IHB5LTEgcm91bmRlZCBib3JkZXIgYm9yZGVyLXJlZC04MDAvNDAgYmctemluYy04MDAvMjAgaG92ZXI6YmctemluYy04MDAvNTAgY3Vyc29yLXBvaW50ZXJcIlxyXG4gICAgICAgICAgICA+XHJcbiAgICAgICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwiaC0xLjUgdy0xLjUgcm91bmRlZC1mdWxsIGJnLXJlZC01MDAgYW5pbWF0ZS1wdWxzZSBzaHJpbmstMFwiIC8+XHJcbiAgICAgICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwidGV4dC1bOXB4XSBmb250LWJvbGQgdGV4dC1yZWQtNDAwIHNocmluay0wXCI+e3QoJ+KXjyBMSVZFJyl9PC9zcGFuPlxyXG4gICAgICAgICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cInRleHQtWzEwcHhdIHRleHQtemluYy0zMDAgdHJ1bmNhdGVcIj57c2VsZWN0ZWRDaGFubmVsRmlyc3RMaXZlRW50cnkudGl0bGV9PC9zcGFuPlxyXG4gICAgICAgICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cInRleHQtWzlweF0gdGV4dC16aW5jLTUwMCBzaHJpbmstMCBtbC1hdXRvXCI+e3QoJ0xJVkUnKX08L3NwYW4+XHJcbiAgICAgICAgICAgICAge3NlbGVjdGVkQ2hhbm5lbEZpcnN0TGl2ZUVudHJ5LnZpZXdlcnMgIT0gbnVsbCAmJiAoXHJcbiAgICAgICAgICAgICAgICA8c3BhbiBjbGFzc05hbWU9XCJ0ZXh0LVs5cHhdIHRleHQtemluYy01MDAgc2hyaW5rLTBcIj57c2VsZWN0ZWRDaGFubmVsRmlyc3RMaXZlRW50cnkudmlld2Vyc313PC9zcGFuPlxyXG4gICAgICAgICAgICAgICl9XHJcbiAgICAgICAgICAgIDwvZGl2PlxyXG4gICAgICAgICAgKX1cclxuICAgICAgICAgIDxwIGNsYXNzTmFtZT1cInRleHQtY2VudGVyIHRleHQtemluYy02MDAgZm9udC1tb25vIHRleHQtWzEwcHhdIHB5LTNcIj5cclxuICAgICAgICAgICAge2NoYW5uZWxDb250ZW50RmlsdGVyID09PSAnc2hvcnRzJ1xyXG4gICAgICAgICAgICAgID8gdCgnTm8gc2hvcnRzJylcclxuICAgICAgICAgICAgICA6IGNoYW5uZWxDb250ZW50RmlsdGVyID09PSAnY2xpcHMnXHJcbiAgICAgICAgICAgICAgICA/IHQoJ05vIGNsaXBzJylcclxuICAgICAgICAgICAgICAgIDogY2hhbm5lbENvbnRlbnRGaWx0ZXIgPT09ICdzdHJlYW1zJ1xyXG4gICAgICAgICAgICAgICAgICA/IHQoJ05vIFZPRHMnKVxyXG4gICAgICAgICAgICAgICAgICA6ICh5b3V0dWJlUGxhdGZvcm1Pbmx5ID8gdCgnTm8gdmlkZW9zJykgOiB0KCdObyBWT0RzJykpfVxyXG4gICAgICAgICAgPC9wPlxyXG4gICAgICAgIDwvPlxyXG4gICAgICApIDogKFxyXG4gICAgICAgIDxkaXYgY2xhc3NOYW1lPVwiZmxleCBmbGV4LWNvbCBnYXAtMVwiPlxyXG4gICAgICAgICAge3NlbGVjdGVkQ2hhbm5lbFZvZFVybHMuc2l6ZSA+IDAgJiYgKFxyXG4gICAgICAgICAgICA8ZGl2IGNsYXNzTmFtZT1cImZsZXggaXRlbXMtY2VudGVyIGp1c3RpZnktYmV0d2VlbiBtYi0xXCI+XHJcbiAgICAgICAgICAgICAgPGxhYmVsIGNsYXNzTmFtZT1cImZsZXggaXRlbXMtY2VudGVyIGdhcC0xLjUgdGV4dC1bOXB4XSBmb250LW1vbm8gdGV4dC16aW5jLTUwMCBjdXJzb3ItcG9pbnRlciBob3Zlcjp0ZXh0LXppbmMtMzAwXCI+XHJcbiAgICAgICAgICAgICAgICA8aW5wdXRcclxuICAgICAgICAgICAgICAgICAgdHlwZT1cImNoZWNrYm94XCJcclxuICAgICAgICAgICAgICAgICAgY2hlY2tlZD17c2VsZWN0ZWRDaGFubmVsVm9kVXJscy5zaXplID09PSB2aXNpYmxlQ2hhbm5lbFZpZGVvcy5sZW5ndGh9XHJcbiAgICAgICAgICAgICAgICAgIG9uQ2hhbmdlPXsoKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgICAgaWYgKHNlbGVjdGVkQ2hhbm5lbFZvZFVybHMuc2l6ZSA9PT0gdmlzaWJsZUNoYW5uZWxWaWRlb3MubGVuZ3RoKSB7XHJcbiAgICAgICAgICAgICAgICAgICAgICBzZXRTZWxlY3RlZENoYW5uZWxWb2RVcmxzKG5ldyBTZXQoKSk7XHJcbiAgICAgICAgICAgICAgICAgICAgfSBlbHNlIHtcclxuICAgICAgICAgICAgICAgICAgICAgIHNldFNlbGVjdGVkQ2hhbm5lbFZvZFVybHMobmV3IFNldCh2aXNpYmxlQ2hhbm5lbFZpZGVvcy5tYXAodiA9PiBidWlsZFZvZFVybCh2KSkpKTtcclxuICAgICAgICAgICAgICAgICAgICB9XHJcbiAgICAgICAgICAgICAgICAgIH19XHJcbiAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cInNocmluay0wXCJcclxuICAgICAgICAgICAgICAgICAgc3R5bGU9e3ZvZENoZWNrYm94U3R5bGUoJyNhMWExYWEnKX1cclxuICAgICAgICAgICAgICAgIC8+XHJcbiAgICAgICAgICAgICAgICB7dCgnU2VsZWN0IGFsbCcpfVxyXG4gICAgICAgICAgICAgIDwvbGFiZWw+XHJcbiAgICAgICAgICAgICAgPGJ1dHRvblxyXG4gICAgICAgICAgICAgICAgdHlwZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgICAgICBvbkNsaWNrPXtoYW5kbGVCdWxrRG93bmxvYWRDaGFubmVsVm9kc31cclxuICAgICAgICAgICAgICAgIGNsYXNzTmFtZT17cGxhdGZvcm1CdWxrRG93bmxvYWRCdG4oYnVsa0Rvd25sb2FkUGxhdGZvcm0sIGJ1bGtEb3dubG9hZFBsYXRmb3Jtcy5zaXplID4gMSl9XHJcbiAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAgPERvd25sb2FkIHNpemU9ezEwfSAvPiB7dCgnRG93bmxvYWQge2NvdW50fScsIHsgY291bnQ6IHNlbGVjdGVkQ2hhbm5lbFZvZFVybHMuc2l6ZSB9KX1cclxuICAgICAgICAgICAgICA8L2J1dHRvbj5cclxuICAgICAgICAgICAgPC9kaXY+XHJcbiAgICAgICAgICApfVxyXG4gICAgICAgICAgPGRpdiBjbGFzc05hbWU9e2BmbGV4IGZsZXgtY29sIGdhcC0xIHRyYW5zaXRpb24tb3BhY2l0eSBkdXJhdGlvbi0xNTAgJHtjaGFubmVsc0xvYWRpbmcgPyAnb3BhY2l0eS02MCcgOiAnJ31gfT5cclxuICAgICAgICAgIHtzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeSAmJiAoXHJcbiAgICAgICAgICAgIDxkaXZcclxuICAgICAgICAgICAgICByb2xlPVwiYnV0dG9uXCJcclxuICAgICAgICAgICAgICB0YWJJbmRleD17MH1cclxuICAgICAgICAgICAgICBvbkNsaWNrPXsoKSA9PiB2b2lkIG9wZW5MaXZlUHJldmlldyhzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeSwgc2VsZWN0ZWRDaGFubmVsTGl2ZUVudHJpZXMsIHNlbGVjdGVkQ2hhbm5lbD8uZGlzcGxheU5hbWUsIHNlbGVjdGVkQ2hhbm5lbCl9XHJcbiAgICAgICAgICAgICAgb25LZXlEb3duPXsoZSkgPT4geyBpZiAoZS5rZXkgPT09ICdFbnRlcicgfHwgZS5rZXkgPT09ICcgJykgeyBlLnByZXZlbnREZWZhdWx0KCk7IHZvaWQgb3BlbkxpdmVQcmV2aWV3KHNlbGVjdGVkQ2hhbm5lbEZpcnN0TGl2ZUVudHJ5LCBzZWxlY3RlZENoYW5uZWxMaXZlRW50cmllcyk7IH0gfX1cclxuICAgICAgICAgICAgICBvbk1vdXNlRW50ZXI9eygpID0+IHZvaWQgcHJlZmV0Y2hMaXZlU2Vzc2lvbihzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeSl9XHJcbiAgICAgICAgICAgICAgY2xhc3NOYW1lPVwiZmxleCBpdGVtcy1jZW50ZXIgZ2FwLTEuNSBweC0xLjUgcHktMSByb3VuZGVkIGJvcmRlciBib3JkZXItcmVkLTgwMC80MCBiZy16aW5jLTgwMC8yMCBob3ZlcjpiZy16aW5jLTgwMC81MCBjdXJzb3ItcG9pbnRlclwiXHJcbiAgICAgICAgICAgID5cclxuICAgICAgICAgICAgICA8c3BhbiBjbGFzc05hbWU9XCJoLTEuNSB3LTEuNSByb3VuZGVkLWZ1bGwgYmctcmVkLTUwMCBhbmltYXRlLXB1bHNlIHNocmluay0wXCIgLz5cclxuICAgICAgICAgICAgICA8c3BhbiBjbGFzc05hbWU9XCJ0ZXh0LVs5cHhdIGZvbnQtYm9sZCB0ZXh0LXJlZC00MDAgc2hyaW5rLTBcIj57dCgn4pePIExJVkUnKX08L3NwYW4+XHJcbiAgICAgICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwidGV4dC1bMTBweF0gdGV4dC16aW5jLTMwMCB0cnVuY2F0ZVwiPntzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeS50aXRsZX08L3NwYW4+XHJcbiAgICAgICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwidGV4dC1bOXB4XSB0ZXh0LXppbmMtNTAwIHNocmluay0wIG1sLWF1dG9cIj57dCgnTElWRScpfTwvc3Bhbj5cclxuICAgICAgICAgICAgICB7c2VsZWN0ZWRDaGFubmVsRmlyc3RMaXZlRW50cnkudmlld2VycyAhPSBudWxsICYmIChcclxuICAgICAgICAgICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cInRleHQtWzlweF0gdGV4dC16aW5jLTUwMCBzaHJpbmstMFwiPntzZWxlY3RlZENoYW5uZWxGaXJzdExpdmVFbnRyeS52aWV3ZXJzfXc8L3NwYW4+XHJcbiAgICAgICAgICAgICAgKX1cclxuICAgICAgICAgICAgPC9kaXY+XHJcbiAgICAgICAgICApfVxyXG4gICAgICAgICAgey8qIGBkYXRhLXZvZC1yb3dgIC8gYGRhdGEtdm9kLXBsYXRmb3JtYCBhcmUgdGhlIGFjY2VwdGFuY2VcclxuICAgICAgICAgICAgICBpbnN0cnVtZW50J3Mgc3RhYmxlIGhhbmRsZXMgKHNjcmlwdHMvdmVyaWZ5LWxpdmUtcHJldmlldy0zcy5tanMpLlxyXG4gICAgICAgICAgICAgIEl0cyB2b2QgYXJtIHVzZWQgdG8gaHVudCBmb3IgXCJ0aGUgc2hvcnRlc3QgZWxlbWVudCB3aG9zZSB0ZXh0XHJcbiAgICAgICAgICAgICAgbG9va3MgbGlrZSBNTTpTU1wiIGFueXdoZXJlIGluIHRoZSBkb2N1bWVudCwgd2hpY2ggY2FuIGxhbmQgb24gYVxyXG4gICAgICAgICAgICAgIGxpdmUgcm93J3MgdXB0aW1lIG9yIGFub3RoZXIgY2hhbm5lbCdzIGxpc3QgYW5kIGNsaWNrIHNvbWV0aGluZ1xyXG4gICAgICAgICAgICAgIGluZXJ0IOKAlCByZXBvcnRlZCBhcyBOTyBNRURJQSwgYSBwcm9kdWN0IHZlcmRpY3QgZm9yIHRoZVxyXG4gICAgICAgICAgICAgIGluc3RydW1lbnQncyBvd24gbWlzcy4gKi99XHJcbiAgICAgICAgICB7dmlzaWJsZUNoYW5uZWxWaWRlb3MubWFwKCh2LCBpKSA9PiB7XHJcbiAgICAgICAgICAgIGNvbnN0IGZ1bGxVcmwgPSBidWlsZFZvZFVybCh2KTtcclxuICAgICAgICAgICAgY29uc3Qgc3VibGluZSA9IGNoYW5uZWxWb2RTdWJsaW5lKHYpO1xyXG4gICAgICAgICAgICBjb25zdCBkdXJTZWMgPSBjaGFubmVsVmlkZW9EdXJhdGlvblNlYyh2KTtcclxuICAgICAgICAgICAgY29uc3QgaXNDbGlwSXRlbSA9IHYuY29udGVudF9raW5kID09PSAnY2xpcCcgfHwgaXNDbGlwTGlrZUZpbHRlcihjaGFubmVsQ29udGVudEZpbHRlcik7XHJcbiAgICAgICAgICAgIGNvbnN0IGlzU2hvcnRJdGVtID0gaXNTaG9ydHNWaWRlbyh2KTtcclxuICAgICAgICAgICAgY29uc3QgaXNNZW1iZXJzT25seSA9IGlzTWVtYmVyc09ubHlWaWRlbyh2KTtcclxuICAgICAgICAgICAgY29uc3QgaXNTeW50aGV0aWNZdCA9ICh2LnBsYXRmb3JtIHx8ICcnKS50b0xvd2VyQ2FzZSgpID09PSAneW91dHViZScgJiYgaXNTeW50aGV0aWNBcmNoaXZlSWQodi5pZCk7XHJcbiAgICAgICAgICAgIGNvbnN0IGlzQWN0aXZlVm9kID0gdXJsLnRyaW0oKSA9PT0gZnVsbFVybC50cmltKCk7XHJcbiAgICAgICAgICAgIGNvbnN0IHJvd0FjY2VudCA9IHBsYXRmb3JtQWNjZW50Q29sb3Iodi5wbGF0Zm9ybSk7XHJcbiAgICAgICAgICAgIGNvbnN0IHJvd0JvcmRlciA9IHBsYXRmb3JtQWN0aXZlQm9yZGVyKHYucGxhdGZvcm0pO1xyXG4gICAgICAgICAgICAvLyBUSEUgQ0xJQ0snUyBGSVJTVCBSRVFVRVNUIFNUQVJUUyBIRVJFLCBub3QgaW4gdGhlIHBvcHVwJ3MgbW91bnRcclxuICAgICAgICAgICAgLy8gZWZmZWN0LiBgcG9pbnRlcmRvd25gIChhbmQgYGZvY3VzYCwgZm9yIHRoZSBrZXlib2FyZCkgcHJlY2VkZXNcclxuICAgICAgICAgICAgLy8gYGNsaWNrYCBvbiBXaW5kb3dzLCBhbmQgdGhlIHBvcHVwIGlzIG9ubHkgbW91bnRlZCBhIHN0YXRlIHVwZGF0ZVxyXG4gICAgICAgICAgICAvLyArIHJlbmRlciArIGVmZmVjdCBsYXRlciDigJQgbWVhc3VyZWQgMjAyNi0xMS0wOTogdGhlIHdhcm0gY2xpY2snc1xyXG4gICAgICAgICAgICAvLyBzZXNzaW9uIHJlcXVlc3QgbGVmdCB0aGUgYnJvd3NlciA5NC00ODMgbXMgYWZ0ZXIgdGhlIGNsaWNrLCB3aGlsZVxyXG4gICAgICAgICAgICAvLyB0aGUgYmVzdCBhcm1zIGZpbmlzaGVkIGluIDMyMi0zMzAgbXMuIFRoZSBwb3B1cCBjbGFpbXMgdGhpc1xyXG4gICAgICAgICAgICAvLyBzZXNzaW9uLCBzbyB0aGUgY2xpY2sgc3RpbGwgY3JlYXRlcyBleGFjdGx5IG9uZS5cclxuICAgICAgICAgICAgY29uc3QgZWFybHlQcmV2aWV3U2Vzc2lvbiA9ICgpID0+IHtcclxuICAgICAgICAgICAgICBpZiAoaXNTeW50aGV0aWNZdCkgcmV0dXJuO1xyXG4gICAgICAgICAgICAgIHN0YXJ0RWFybHlQcmV2aWV3U2Vzc2lvbih7XHJcbiAgICAgICAgICAgICAgICB1cmw6IGZ1bGxVcmwsXHJcbiAgICAgICAgICAgICAgICBkdXJhdGlvblNlYzogZHVyU2VjID8/IDAsXHJcbiAgICAgICAgICAgICAgICBwcmVmZXJIZWlnaHQ6IGluaXRpYWxQcmV2aWV3UHJlZmVySGVpZ2h0KFxyXG4gICAgICAgICAgICAgICAgICBpc0NsaXBJdGVtLFxyXG4gICAgICAgICAgICAgICAgICBtZWFzdXJlUGxheWVySGVpZ2h0Q2FwKG51bGwpLFxyXG4gICAgICAgICAgICAgICAgICB7IHlvdXR1YmU6IGlzWW91dHViZVBsYXRmb3JtTGFiZWwodi5wbGF0Zm9ybSkgfSxcclxuICAgICAgICAgICAgICAgICksXHJcbiAgICAgICAgICAgICAgfSk7XHJcbiAgICAgICAgICAgIH07XHJcbiAgICAgICAgICAgIHJldHVybiAoXHJcbiAgICAgICAgICAgICAgPGRpdlxyXG4gICAgICAgICAgICAgICAga2V5PXtgJHt2LnBsYXRmb3JtfS0ke3YuaWR9LSR7aX1gfVxyXG4gICAgICAgICAgICAgICAgcm9sZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgICAgICB0YWJJbmRleD17aXNTeW50aGV0aWNZdCA/IC0xIDogMH1cclxuICAgICAgICAgICAgICAgIGFyaWEtZGlzYWJsZWQ9e2lzU3ludGhldGljWXQgfHwgdW5kZWZpbmVkfVxyXG4gICAgICAgICAgICAgICAgdGl0bGU9e2lzU3ludGhldGljWXQgPyB0KCdMaXZlIGNoYXQgY2FwdHVyZSDigJQgbm8gdmlkZW8nKSA6IHVuZGVmaW5lZH1cclxuICAgICAgICAgICAgICAgIGRhdGEtdm9kLXJvdz1cInRydWVcIlxyXG4gICAgICAgICAgICAgICAgZGF0YS12b2QtcGxhdGZvcm09eyh2LnBsYXRmb3JtIHx8ICcnKS50b0xvd2VyQ2FzZSgpfVxyXG4gICAgICAgICAgICAgICAgZGF0YS15b3V0dWJlLXdhcm09e2lzWW91dHViZVBsYXRmb3JtTGFiZWwodi5wbGF0Zm9ybSkgJiYgIWlzTWVtYmVyc09ubHkgJiYgIWlzQ2xpcEl0ZW0gJiYgIWlzU2hvcnRJdGVtID8gZnVsbFVybCA6IHVuZGVmaW5lZH1cclxuICAgICAgICAgICAgICAgIC8vIFRIRSBST1cgSVMgV0hBVCBUSEUgVVNFUiBQUkVTU0VTLiBgb25DbGlja2AgKHNlbGVjdFZvZCDihpJcclxuICAgICAgICAgICAgICAgIC8vIHBvcHVwIG1vdW50KSBydW5zIGEgc3RhdGUgdXBkYXRlICsgcmVuZGVyICsgZWZmZWN0IGxhdGVyO1xyXG4gICAgICAgICAgICAgICAgLy8gYHBvaW50ZXJkb3duYCBwcmVjZWRlcyBpdCBvbiBXaW5kb3dzIGJ5IGRlc2lnbiwgc28gdGhlXHJcbiAgICAgICAgICAgICAgICAvLyBzZXNzaW9uIHJlcXVlc3QgbGVhdmVzIGhlcmUuIE9uZSBzZXNzaW9uIHBlciBVUkw6IHRoZSBwb3B1cFxyXG4gICAgICAgICAgICAgICAgLy8gY2xhaW1zIGl0IChgdGFrZUVhcmx5UHJldmlld1Nlc3Npb25gKSwgYW5kIGFuIHVuY29uc3VtZWQgb25lXHJcbiAgICAgICAgICAgICAgICAvLyBpcyBkZWxldGVkIGFmdGVyIDIwIHMuXHJcbiAgICAgICAgICAgICAgICBvblBvaW50ZXJEb3duPXtlYXJseVByZXZpZXdTZXNzaW9ufVxyXG4gICAgICAgICAgICAgICAgb25Gb2N1cz17ZWFybHlQcmV2aWV3U2Vzc2lvbn1cclxuICAgICAgICAgICAgICAgIG9uQ2xpY2s9eygpID0+IHtcclxuICAgICAgICAgICAgICAgICAgaWYgKGlzU3ludGhldGljWXQpIHJldHVybjtcclxuICAgICAgICAgICAgICAgICAgc2VsZWN0Vm9kKGZ1bGxVcmwsIHtcclxuICAgICAgICAgICAgICAgICAgcGxhdGZvcm06IHYucGxhdGZvcm0sXHJcbiAgICAgICAgICAgICAgICAgIHBsYXRmb3JtTGlzdEluZGV4OiB2LnBsYXRmb3JtTGlzdEluZGV4LFxyXG4gICAgICAgICAgICAgICAgICBpc0NsaXA6IGlzQ2xpcEl0ZW0sXHJcbiAgICAgICAgICAgICAgICB9LCB7XHJcbiAgICAgICAgICAgICAgICAgIGR1cmF0aW9uU2VjOiBkdXJTZWMgPz8gdW5kZWZpbmVkLFxyXG4gICAgICAgICAgICAgICAgICB0aXRsZTogdi50aXRsZSB8fCB1bmRlZmluZWQsXHJcbiAgICAgICAgICAgICAgICAgIHRodW1ibmFpbFVybDogdi50aHVtYm5haWxfdXJsID8/IHVuZGVmaW5lZCxcclxuICAgICAgICAgICAgICAgICAgY3JlYXRlZEF0OiB2LmNyZWF0ZWRfYXQgPz8gbnVsbCxcclxuICAgICAgICAgICAgICAgICAgdmlld3M6IHYudmlld3MgPz8gbnVsbCxcclxuICAgICAgICAgICAgICAgICAgY2hhbm5lbDogdi5jaGFubmVsLFxyXG4gICAgICAgICAgICAgICAgICBza2lwTmV0d29yazogdHJ1ZSxcclxuICAgICAgICAgICAgICAgIH0pfX1cclxuICAgICAgICAgICAgICAgIG9uTW91c2VFbnRlcj17KCkgPT4ge1xyXG4gICAgICAgICAgICAgICAgICAvLyBUaGUgcGxhdGZvcm0gaXMgdGhlIFVJIExBQkVMICgnWW91VHViZScpLCBzbyB0aGlzXHJcbiAgICAgICAgICAgICAgICAgIC8vIGRlY2lzaW9uIGxpdmVzIGluIG9uZSB0ZXN0ZWQgaGVscGVyOiBjb21wYXJpbmcgdGhlXHJcbiAgICAgICAgICAgICAgICAgIC8vIGxhYmVsIHRvIHRoZSBsb3dlcmNhc2Ugc2x1ZyBoZXJlIG1hZGUgdGhlIFlvdVR1YmVcclxuICAgICAgICAgICAgICAgICAgLy8gYnJhbmNoIGRlYWQgYW5kIHNlbnQgWW91VHViZSByb3dzIGRvd24gdGhlIFR3aXRjaFxyXG4gICAgICAgICAgICAgICAgICAvLyB3YXJtLCB3aGljaCByZWZ1c2VzIGEgWW91VHViZSBVUkwgKDIwMjYtMTAtMjgpLlxyXG4gICAgICAgICAgICAgICAgICBjb25zdCB3YXJtS2luZCA9IGNoYW5uZWxSb3dXYXJtS2luZCh2LnBsYXRmb3JtLCB7XHJcbiAgICAgICAgICAgICAgICAgICAgbWVtYmVyc09ubHk6IGlzTWVtYmVyc09ubHksXHJcbiAgICAgICAgICAgICAgICAgICAgY2xpcDogaXNDbGlwSXRlbSxcclxuICAgICAgICAgICAgICAgICAgICBzaG9ydDogaXNTaG9ydEl0ZW0sXHJcbiAgICAgICAgICAgICAgICAgIH0pO1xyXG4gICAgICAgICAgICAgICAgICBpZiAod2FybUtpbmQgPT09ICd5b3V0dWJlJykge1xyXG4gICAgICAgICAgICAgICAgICAgIHdhcm1Zb3V0dWJlUHJldmlldyhmdWxsVXJsKTtcclxuICAgICAgICAgICAgICAgICAgICAvLyBsb25nZXItZGVsYXkgZnVsbC1WT0QgbXV4IG9uIGhvdmVyLlxyXG4gICAgICAgICAgICAgICAgICAgIC8vIEZpcmVzIGFmdGVyIH4xcyBvZiBtb3VzZSByZXN0IHNvIGl0IG9ubHkgcnVuc1xyXG4gICAgICAgICAgICAgICAgICAgIC8vIHdoZW4gdGhlIHVzZXIgaXMgZ2VudWluZWx5IGJyb3dzaW5nIHJhdGhlciB0aGFuXHJcbiAgICAgICAgICAgICAgICAgICAgLy8gc3dlZXBpbmcgdGhlIGxpc3QuIENhY2hlIGhpdCBtYWtlcyB0aGUgbmV4dFxyXG4gICAgICAgICAgICAgICAgICAgIC8vIGNsaWNrIH5pbnN0YW50IGZyb20gbG9jYWwgTVA0LlxyXG4gICAgICAgICAgICAgICAgICAgIHdhcm1Zb3V0dWJlUHJldmlld0Z1bGwoZnVsbFVybCwgMTAwMCk7XHJcbiAgICAgICAgICAgICAgICAgIH0gZWxzZSBpZiAod2FybUtpbmQgPT09ICd2b2QnKSB7XHJcbiAgICAgICAgICAgICAgICAgICAgLy8gVHdpdGNoL0tpY2sgaGFkIE5PIGhvdmVyIHdhcm0gYXQgYWxsOiB0aGUgY2xpY2tcclxuICAgICAgICAgICAgICAgICAgICAvLyBwYWlkIHRoZSB3aG9sZSByZXNvbHZlIGJlZm9yZSBhc2tpbmcgZm9yIGFcclxuICAgICAgICAgICAgICAgICAgICAvLyBwbGF5bGlzdCAoNDA5LTEgMDY5IG1zIGluIFBPU1QgL2FwaS9wcmV2aWV3L3Nlc3Npb24pLlxyXG4gICAgICAgICAgICAgICAgICAgIHdhcm1Ud2l0Y2hWb2RQcmV2aWV3KGZ1bGxVcmwpO1xyXG4gICAgICAgICAgICAgICAgICB9XHJcbiAgICAgICAgICAgICAgICB9fVxyXG4gICAgICAgICAgICAgICAgb25Nb3VzZUxlYXZlPXsoKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgIGlmIChpc1lvdXR1YmVQbGF0Zm9ybUxhYmVsKHYucGxhdGZvcm0pICYmICFpc01lbWJlcnNPbmx5KSBjYW5jZWxXYXJtWW91dHViZVByZXZpZXdGdWxsKGZ1bGxVcmwpO1xyXG4gICAgICAgICAgICAgICAgfX1cclxuICAgICAgICAgICAgICAgIG9uS2V5RG93bj17KGUpID0+IHtcclxuICAgICAgICAgICAgICAgICAgaWYgKGlzU3ludGhldGljWXQpIHJldHVybjtcclxuICAgICAgICAgICAgICAgICAgaWYgKGUua2V5ID09PSAnRW50ZXInIHx8IGUua2V5ID09PSAnICcpIHtcclxuICAgICAgICAgICAgICAgICAgICBlLnByZXZlbnREZWZhdWx0KCk7XHJcbiAgICAgICAgICAgICAgICAgICAgc2VsZWN0Vm9kKGZ1bGxVcmwsIHtcclxuICAgICAgICAgICAgICAgICAgICAgIHBsYXRmb3JtOiB2LnBsYXRmb3JtLFxyXG4gICAgICAgICAgICAgICAgICAgICAgcGxhdGZvcm1MaXN0SW5kZXg6IHYucGxhdGZvcm1MaXN0SW5kZXgsXHJcbiAgICAgICAgICAgICAgICAgICAgICBpc0NsaXA6IGlzQ2xpcEl0ZW0sXHJcbiAgICAgICAgICAgICAgICAgICAgfSwge1xyXG4gICAgICAgICAgICAgICAgICAgICAgZHVyYXRpb25TZWM6IGR1clNlYyA/PyB1bmRlZmluZWQsXHJcbiAgICAgICAgICAgICAgICAgICAgICB0aXRsZTogdi50aXRsZSB8fCB1bmRlZmluZWQsXHJcbiAgICAgICAgICAgICAgICAgICAgICB0aHVtYm5haWxVcmw6IHYudGh1bWJuYWlsX3VybCA/PyB1bmRlZmluZWQsXHJcbiAgICAgICAgICAgICAgICAgICAgICBjcmVhdGVkQXQ6IHYuY3JlYXRlZF9hdCA/PyBudWxsLFxyXG4gICAgICAgICAgICAgICAgICAgICAgdmlld3M6IHYudmlld3MgPz8gbnVsbCxcclxuICAgICAgICAgICAgICAgICAgICAgIGNoYW5uZWw6IHYuY2hhbm5lbCxcclxuICAgICAgICAgICAgICAgICAgICAgIHNraXBOZXR3b3JrOiB0cnVlLFxyXG4gICAgICAgICAgICAgICAgICAgIH0pO1xyXG4gICAgICAgICAgICAgICAgICB9XHJcbiAgICAgICAgICAgICAgICB9fVxyXG4gICAgICAgICAgICAgICAgZGF0YS1mcmFtZS1jYXJkPXtmcmFtZU1vZGUgPyBmdWxsVXJsIDogdW5kZWZpbmVkfVxyXG4gICAgICAgICAgICAgICAgZHJhZ2dhYmxlPXtmcmFtZU1vZGUgfHwgdW5kZWZpbmVkfVxyXG4gICAgICAgICAgICAgICAgb25EcmFnU3RhcnQ9e2ZyYW1lTW9kZSA/IChlOiBSZWFjdC5EcmFnRXZlbnQpID0+IHtcclxuICAgICAgICAgICAgICAgICAgZS5kYXRhVHJhbnNmZXIuc2V0RGF0YSgndGV4dC9wbGFpbicsIGZ1bGxVcmwpO1xyXG4gICAgICAgICAgICAgICAgICBlLmRhdGFUcmFuc2Zlci5lZmZlY3RBbGxvd2VkID0gJ21vdmUnO1xyXG4gICAgICAgICAgICAgICAgfSA6IHVuZGVmaW5lZH1cclxuICAgICAgICAgICAgICAgIGNsYXNzTmFtZT17YGZsZXggaXRlbXMtY2VudGVyIGdhcC0xIGJvcmRlciBiZy16aW5jLTk1MCBweC0yIHB5LTEuNSBob3Zlcjpib3JkZXItemluYy02MDAgaG92ZXI6dGV4dC13aGl0ZSAke2lzU3ludGhldGljWXQgPyAnY3Vyc29yLW5vdC1hbGxvd2VkJyA6ICdjdXJzb3ItcG9pbnRlciBncm91cCd9ICR7XHJcbiAgICAgICAgICAgICAgICAgIGlzQWN0aXZlVm9kID8gYCR7cm93Qm9yZGVyfSBiZy16aW5jLTkwMGAgOiAnYm9yZGVyLXppbmMtODAwJ1xyXG4gICAgICAgICAgICAgICAgfWB9XHJcbiAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAgPGxhYmVsXHJcbiAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cImZsZXggaXRlbXMtY2VudGVyIHNlbGYtc3RyZXRjaCBwbC0yIC1tbC0yIHByLTEgY3Vyc29yLXBvaW50ZXJcIlxyXG4gICAgICAgICAgICAgICAgICBvbkNsaWNrPXsoZSkgPT4ge1xyXG4gICAgICAgICAgICAgICAgICAgIGUucHJldmVudERlZmF1bHQoKTtcclxuICAgICAgICAgICAgICAgICAgICBlLnN0b3BQcm9wYWdhdGlvbigpO1xyXG4gICAgICAgICAgICAgICAgICAgIGlmIChpc1N5bnRoZXRpY1l0KSByZXR1cm47XHJcbiAgICAgICAgICAgICAgICAgICAgdG9nZ2xlQ2hhbm5lbFZvZFNlbGVjdGlvbihmdWxsVXJsKTtcclxuICAgICAgICAgICAgICAgICAgfX1cclxuICAgICAgICAgICAgICAgID5cclxuICAgICAgICAgICAgICAgICAgPGlucHV0XHJcbiAgICAgICAgICAgICAgICAgICAgdHlwZT1cImNoZWNrYm94XCJcclxuICAgICAgICAgICAgICAgICAgICBjaGVja2VkPXtzZWxlY3RlZENoYW5uZWxWb2RVcmxzLmhhcyhmdWxsVXJsKX1cclxuICAgICAgICAgICAgICAgICAgICByZWFkT25seVxyXG4gICAgICAgICAgICAgICAgICAgIHRhYkluZGV4PXstMX1cclxuICAgICAgICAgICAgICAgICAgICBkaXNhYmxlZD17aXNTeW50aGV0aWNZdH1cclxuICAgICAgICAgICAgICAgICAgICBjbGFzc05hbWU9XCJzaHJpbmstMCBwb2ludGVyLWV2ZW50cy1ub25lXCJcclxuICAgICAgICAgICAgICAgICAgICBzdHlsZT17dm9kQ2hlY2tib3hTdHlsZShyb3dBY2NlbnQpfVxyXG4gICAgICAgICAgICAgICAgICAvPlxyXG4gICAgICAgICAgICAgICAgPC9sYWJlbD5cclxuICAgICAgICAgICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cIkBtYXgteHM6aGlkZGVuIHNocmluay0wXCI+PENoYW5uZWxDbGlwVGh1bWIgdmlkZW89e3Z9IC8+PC9zcGFuPlxyXG4gICAgICAgICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwiQG1heC14czpoaWRkZW4gc2hyaW5rLTBcIj48Q2hhbm5lbExpc3RJbmRleEJhZGdlIHBsYXRmb3JtPXt2LnBsYXRmb3JtfSBpbmRleD17di5wbGF0Zm9ybUxpc3RJbmRleH0gLz48L3NwYW4+XHJcbiAgICAgICAgICAgICAgICA8ZGl2IGNsYXNzTmFtZT1cImZsZXgtMSBtaW4tdy0wIHRleHQtbGVmdCB0ZXh0LVsxMXB4XSBmb250LW1vbm8gdGV4dC16aW5jLTMwMCBncm91cC1ob3Zlcjp0ZXh0LXdoaXRlXCI+XHJcbiAgICAgICAgICAgICAgICAgIDxzcGFuIGNsYXNzTmFtZT1cInRydW5jYXRlIGZsZXggaXRlbXMtY2VudGVyIGdhcC0xXCI+XHJcbiAgICAgICAgICAgICAgICAgICAgPFBsYXRmb3JtVm9kSWNvbiBwbGF0Zm9ybT17di5wbGF0Zm9ybX0gLz5cclxuICAgICAgICAgICAgICAgICAgICA8c3BhbiBjbGFzc05hbWU9XCJ0cnVuY2F0ZVwiPlxyXG4gICAgICAgICAgICAgICAgICAgICAge3YudGl0bGUgfHwgdCgnVW50aXRsZWQnKX1cclxuICAgICAgICAgICAgICAgICAgICAgIHt2LmNoYW5uZWxfbGFuZ3VhZ2UgPyAoXHJcbiAgICAgICAgICAgICAgICAgICAgICAgIDxzcGFuXHJcbiAgICAgICAgICAgICAgICAgICAgICAgICAgdGl0bGU9e2BDaGFubmVsIGxhbmd1YWdlOiAke3YuY2hhbm5lbF9sYW5ndWFnZX1gfVxyXG4gICAgICAgICAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cIm1sLTEgc2hyaW5rLTAgYm9yZGVyIGJvcmRlci16aW5jLTcwMCBweC0xIHB5LXB4IHRleHQtWzhweF0gZm9udC1ib2xkIHVwcGVyY2FzZSB0cmFja2luZy13aWRlciB0ZXh0LXppbmMtNDAwXCJcclxuICAgICAgICAgICAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAgICAgICAgICAgIHt2LmNoYW5uZWxfbGFuZ3VhZ2V9XHJcbiAgICAgICAgICAgICAgICAgICAgICAgIDwvc3Bhbj5cclxuICAgICAgICAgICAgICAgICAgICAgICkgOiBudWxsfVxyXG4gICAgICAgICAgICAgICAgICAgIDwvc3Bhbj5cclxuICAgICAgICAgICAgICAgICAgPC9zcGFuPlxyXG4gICAgICAgICAgICAgICAgICB7c3VibGluZSAmJiAoXHJcbiAgICAgICAgICAgICAgICAgICAgPHNwYW4gY2xhc3NOYW1lPVwidGV4dC1bMTFweF0gdGV4dC16aW5jLTMwMCBibG9jayB0cnVuY2F0ZSBmb250LW1lZGl1bVwiPlxyXG4gICAgICAgICAgICAgICAgICAgICAge3N1YmxpbmV9XHJcbiAgICAgICAgICAgICAgICAgICAgPC9zcGFuPlxyXG4gICAgICAgICAgICAgICAgICApfVxyXG4gICAgICAgICAgICAgICAgPC9kaXY+XHJcbiAgICAgICAgICAgICAgICB7aXNNZW1iZXJzT25seSA/IChcclxuICAgICAgICAgICAgICAgICAgPHNwYW5cclxuICAgICAgICAgICAgICAgICAgICB0aXRsZT17dCgnTWVtYmVycy1vbmx5IHZpZGVvIOKAlCBwcmV2aWV3IHJlcXVpcmVzIGNoYW5uZWwgbWVtYmVyc2hpcCcpfVxyXG4gICAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cInNocmluay0wIGJvcmRlciBib3JkZXItYW1iZXItOTAwIHB4LTEuNSBweS0wLjUgdGV4dC1bOHB4XSBmb250LWJvbGQgdXBwZXJjYXNlIHRyYWNraW5nLXdpZGVyIHRleHQtYW1iZXItNjAwIGZsZXggaXRlbXMtY2VudGVyIGdhcC0wLjUgY3Vyc29yLW5vdC1hbGxvd2VkXCJcclxuICAgICAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAgICAgIDxFeWUgc2l6ZT17MTB9IC8+XHJcbiAgICAgICAgICAgICAgICAgICAgTWVtYmVyc1xyXG4gICAgICAgICAgICAgICAgICA8L3NwYW4+XHJcbiAgICAgICAgICAgICAgICApIDogaXNTeW50aGV0aWNZdCA/IChcclxuICAgICAgICAgICAgICAgICAgPHNwYW5cclxuICAgICAgICAgICAgICAgICAgICB0aXRsZT17dCgnTGl2ZSBjaGF0IGNhcHR1cmUg4oCUIG5vIHZpZGVvJyl9XHJcbiAgICAgICAgICAgICAgICAgICAgY2xhc3NOYW1lPVwic2hyaW5rLTAgYm9yZGVyIGJvcmRlci16aW5jLTgwMCBweC0xLjUgcHktMC41IHRleHQtWzhweF0gZm9udC1ib2xkIHVwcGVyY2FzZSB0cmFja2luZy13aWRlciB0ZXh0LXppbmMtNjAwIGZsZXggaXRlbXMtY2VudGVyIGdhcC0wLjUgY3Vyc29yLW5vdC1hbGxvd2VkXCJcclxuICAgICAgICAgICAgICAgICAgPlxyXG4gICAgICAgICAgICAgICAgICAgIDxFeWUgc2l6ZT17MTB9IC8+XHJcbiAgICAgICAgICAgICAgICAgICAgQ2hhdCBvbmx5XHJcbiAgICAgICAgICAgICAgICAgIDwvc3Bhbj5cclxuICAgICAgICAgICAgICAgICkgOiAoXHJcbiAgICAgICAgICAgICAgICA8YnV0dG9uXHJcbiAgICAgICAgICAgICAgICAgIHR5cGU9XCJidXR0b25cIlxyXG4gICAgICAgICAgICAgICAgICB0aXRsZT17aXNDbGlwSXRlbSA/IHQoJ1ByZXZpZXcgY2xpcCcpIDogdCgnUHJldmlldyBWT0QnKX1cclxuICAgICAgICAgICAgICAgICAgb25Qb2ludGVyRG93bj17ZWFybHlQcmV2aWV3U2Vzc2lvbn1cclxuICAgICAgICAgICAgICAgICAgb25Gb2N1cz17ZWFybHlQcmV2aWV3U2Vzc2lvbn1cclxuICAgICAgICAgICAgICAgICAgb25Nb3VzZUVudGVyPXsoKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgICAgLy8gU2FtZSBkZWNpc2lvbiBhcyB0aGUgcm93IGJvZHkgLSBvbmUgaGVscGVyLCBvbmVcclxuICAgICAgICAgICAgICAgICAgICAvLyBzcGVsbGluZyBydWxlICh0aGUgcGxhdGZvcm0gaXMgdGhlIFVJIExBQkVMKS5cclxuICAgICAgICAgICAgICAgICAgICBjb25zdCB3YXJtS2luZCA9IGNoYW5uZWxSb3dXYXJtS2luZCh2LnBsYXRmb3JtLCB7IGNsaXA6IGlzQ2xpcEl0ZW0gfSk7XHJcbiAgICAgICAgICAgICAgICAgICAgaWYgKHdhcm1LaW5kID09PSAneW91dHViZScpIHtcclxuICAgICAgICAgICAgICAgICAgICAgIHdhcm1Zb3V0dWJlUHJldmlldyhmdWxsVXJsKTtcclxuICAgICAgICAgICAgICAgICAgICAgIHdhcm1Zb3V0dWJlUHJldmlld0Z1bGwoZnVsbFVybCwgMTAwMCk7XHJcbiAgICAgICAgICAgICAgICAgICAgfSBlbHNlIGlmICh3YXJtS2luZCA9PT0gJ3ZvZCcpIHtcclxuICAgICAgICAgICAgICAgICAgICAgIHdhcm1Ud2l0Y2hWb2RQcmV2aWV3KGZ1bGxVcmwpO1xyXG4gICAgICAgICAgICAgICAgICAgIH1cclxuICAgICAgICAgICAgICAgICAgfX1cclxuICAgICAgICAgICAgICAgICAgb25DbGljaz17KGUpID0+IHtcclxuICAgICAgICAgICAgICAgICAgICBlLnN0b3BQcm9wYWdhdGlvbigpO1xyXG4gICAgICAgICAgICAgICAgICAgIHZvaWQgb3BlbkV4cGxvcmVQbGF5ZXIodik7XHJcbiAgICAgICAgICAgICAgICAgIH19XHJcbiAgICAgICAgICAgICAgICAgIGNsYXNzTmFtZT1cInNocmluay0wIGJvcmRlciBib3JkZXItemluYy03MDAgcHgtMSBweS0wLjUgdGV4dC1bOHB4XSBmb250LWJvbGQgdXBwZXJjYXNlIHRleHQtemluYy00MDAgaG92ZXI6Ym9yZGVyLXdoaXRlIGhvdmVyOnRleHQtd2hpdGUgZmxleCBpdGVtcy1jZW50ZXIgZ2FwLTAuNVwiXHJcbiAgICAgICAgICAgICAgICA+XHJcbiAgICAgICAgICAgICAgICAgIDxFeWUgc2l6ZT17MTB9IC8+XHJcbiAgICAgICAgICAgICAgICAgIFByZXZpZXdcclxuICAgICAgICAgICAgICAgIDwvYnV0dG9uPlxyXG4gICAgICAgICAgICAgICAgKX1cclxuICAgICAgICAgICAgICAgIDxidXR0b25cclxuICAgICAgICAgICAgICAgICAgdHlwZT1cImJ1dHRvblwiXHJcbiAgICAgICAgICAgICAgICAgIHRpdGxlPXtpc1N5bnRoZXRpY1l0ID8gdCgnTGl2ZSBjaGF0IGNhcHR1cmUg4oCUIG5vIHZpZGVvJykgOiB0KCdPcGVuIGluIGJyb3dzZXInKX1cclxuICAgICAgICAgICAgICAgICAgZGlzYWJsZWQ9e2lzU3ludGhldGljWXR9XHJcbiAgICAgICAgICAgICAgICAgIG9uQ2xpY2s9eyhlKSA9PiB7XHJcbiAgICAgICAgICAgICAgICAgICAgZS5zdG9wUHJvcGFnYXRpb24oKTtcclxuICAgICAgICAgICAgICAgICAgICB3aW5kb3cub3BlbihmdWxsVXJsLCAnX2JsYW5rJywgJ25vb3BlbmVyLG5vcmVmZXJyZXInKTtcclxuICAgICAgICAgICAgICAgICAgfX1cclxuICAgICAgICAgICAgICAgICAgY2xhc3NOYW1lPVwidGV4dC16aW5jLTYwMCBob3Zlcjp0ZXh0LXdoaXRlIHAtMSBzaHJpbmstMCBAbWF4LXhzOmhpZGRlbiBkaXNhYmxlZDpvcGFjaXR5LTQwIGRpc2FibGVkOmN1cnNvci1ub3QtYWxsb3dlZCBkaXNhYmxlZDpob3Zlcjp0ZXh0LXppbmMtNjAwXCJcclxuICAgICAgICAgICAgICAgID5cclxuICAgICAgICAgICAgICAgICAgPEV4dGVybmFsTGluayBzaXplPXsxMX0gLz5cclxuICAgICAgICAgICAgICAgIDwvYnV0dG9uPlxyXG4gICAgICAgICAgICAgIDwvZGl2PlxyXG4gICAgICAgICAgICApO1xyXG4gICAgICAgICAgfSl9XHJcbiAgICAgICAgPC9kaXY+XHJcbiAgICAgIDwvZGl2PlxyXG4gICAgICApfVxyXG4gICAgICB7Y2FuRXhwYW5kQ2hhbm5lbExpc3QgJiYgKFxyXG4gICAgICAgIDxidXR0b24gdHlwZT1cImJ1dHRvblwiIG9uQ2xpY2s9e2hhbmRsZUV4cGFuZENoYW5uZWxMaXN0fVxyXG4gICAgICAgICAgY2xhc3NOYW1lPVwidGV4dC1bMTBweF0gZm9udC1tb25vIHRleHQtemluYy01MDAgaG92ZXI6dGV4dC13aGl0ZSB1cHBlcmNhc2VcIj5cclxuICAgICAgICAgICt7Q0hBTk5FTF9FWFBBTkRfU1RFUH0gbW9yZVxyXG4gICAgICAgIDwvYnV0dG9uPlxyXG4gICAgICApfVxyXG4gICAgPC9kaXY+XHJcbiAgKTtcclxufVxyXG4iXSwiZmlsZSI6IkM6L1VzZXJzL0FkbWluaXN0cmFkb3IvRGVza3RvcC9Ob3ZhIHBhc3RhICgzKS9URVNURS9WT0QuUklQL3NyYy9wYW5lbHMvU2VsZWN0ZWRDaGFubmVsUGFuZWwudHN4In0=