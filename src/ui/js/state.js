  const STORAGE_OWNER_KEY = "modelledger_last_owner";
  const STORAGE_DIR_VIEW_KEY = "modelledger_dir_view_mode";
  const LAYER_STRUCTURE_ID = "layer_structure";

  const UNIT_LABELS = {
    Millimeters: { cn: "毫米", abbr: "mm" },
    Centimeters: { cn: "厘米", abbr: "cm" },
    Meters: { cn: "米", abbr: "m" },
    Inches: { cn: "英寸", abbr: "in" },
    Feet: { cn: "英尺", abbr: "ft" },
    None: { cn: "无单位", abbr: "" },
  };

  const GEOMETRY_LABELS = {
    Brep: "实体",
    Extrusion: "挤出体",
    Mesh: "网格",
    NurbsSurface: "曲面",
    Point: "点",
    PointCloud: "点云",
    LineCurve: "直线",
    ArcCurve: "圆弧",
    PolylineCurve: "多段线",
    NurbsCurve: "曲线",
    PolyCurve: "复合曲线",
    InstanceReferenceGeometry: "图块实例",
  };

  const ZONE_META = {
    root: { label: "项目根目录", pill: "neutral" },
    models: { label: "工作分区：模型", pill: "info" },
    scripts: { label: "工作分区：脚本", pill: "teal" },
    images: { label: "工作分区：图片", pill: "ok" },
    texts: { label: "工作分区：文本", pill: "neutral" },
    milestone: { label: "阶段归档 · 只读", pill: "purple" },
    other: { label: "普通目录", pill: "neutral" },
  };

  const PARAM_TYPE_LABELS = {
    slider: { label: "滑块", pill: "info" },
    toggle: { label: "开关", pill: "teal" },
    panel: { label: "面板", pill: "neutral" },
    value_list: { label: "选项列表", pill: "purple" },
    valuelist: { label: "选项列表", pill: "purple" },
  };

  // ==================== 全局状态 ====================
  const state = {
    health: {
      rhino_online: false,
      rhino_listening: false,
      rhino_timed_out: false,
      rhino_version: "",
      active_doc: "",
      doc_modified: false,
      recent_workspaces: [],
      default_workspace: null,
    },

    view: "welcome", // "welcome" | "workspace"
    activeTab: "files", // "files" | "milestones" | "checkouts"

    wsRoot: "",
    workspace: null,

    // Level 1: 目录浏览
    filesLevel: "directory", // "directory" | "detail"
    dirPath: "",
    dirViewMode: loadSavedDirViewMode(), // "list" | "gallery"
    dirTree: null,
    dirLoadSeq: 0,
    dirExpanded: new Set(),
    dirCollapsedManual: new Set(),
    dirChildrenCache: new Map(),

    // Level 2: 文件详情
    detailPath: "",
    detailKind: "", // "model" | "script" | "image" | "text" | "file"
    detailData: null,
    detailLoadSeq: 0,
    textViewMode: "rendered", // "rendered" | "raw"
    imageSiblings: [], // 同目录图片列表

    // 受管模型详情子状态
    modelSubtab: "history", // "history" | "compare" | "checkouts"
    selectedVersionId: "",
    versionLayers: new Map(),
    versionRenderSeq: 0,
    layerIndexBusy: false,
    modelCheckoutCustomMode: false,

    // 受管脚本详情子状态
    script: {
      scriptPath: "",
      subtab: "history", // "history" | "compare"
      selectedVersionId: "",
      paramSource: "snapshot", // "snapshot" | "working"
      showAllParams: false,
      untrackedShowAllParams: false,
      archivedShowAllParams: false,
      outsideShowAllParams: false,
      oldVersion: "",
      newVersion: "",
      diff: null,
      diffFilter: "smart", // "smart" | "changed" | "all"
      selectedParamGuids: new Set(),
      restoreMode: "params", // "params" | "full"
      restorePreview: null,
      loadedPairKey: "",
      diffCache: new Map(),
    },

    compare: {
      modelPath: "",
      modelId: "",
      workspace: "",
      oldVersion: "",
      newVersion: "",
      targetUnits: "Millimeters",
      result: null,
      selectedLayerId: "",
      diff: null,
      preview: null,
      filterChangedOnly: false,
      loadedPairKey: "",
      compareSeq: 0,
      restoreSeq: 0,
    },

    // 阶段归档 & 全项目签出
    milestones: [],
    allCheckouts: [],
    allCheckoutsLoadSeq: 0,
    dirtyModelsCache: [],
    dirtyScriptsCache: [],
    msAutoRecordUserTouched: false,

    // 弹窗上下文
    modalContext: {
      recordKind: "model", // "model" | "script"
      recordRequestId: "",
      trackRequestId: "",
      scriptTrackRequestId: "",
      applyRestoreTarget: null,
      discardRestoreTarget: null,
      expandCheckoutTarget: null,
      checkinTarget: null, // { modelPath, modelName, checkout }
      checkinRequestId: "",
      releaseTarget: null, // { modelPath, modelName, checkout }
    },
  };

  // ==================== DOM 引用 ====================
  const $ = (id) => document.getElementById(id);

  const dom = {
    // 顶部栏
    brandHomeBtn: $("brandHomeBtn"),
    projectBreadcrumb: $("projectBreadcrumb"),
    projectTitleBtn: $("projectTitleBtn"),
    projectTitleText: $("projectTitleText"),
    mainNav: $("mainNav"),
    milestoneCountBadge: $("milestoneCountBadge"),
    checkoutCountBadge: $("checkoutCountBadge"),
    topPackageMilestoneBtn: $("topPackageMilestoneBtn"),
    rhinoStatusBtn: $("rhinoStatusBtn"),
    autoRecordSwitch: $("autoRecordSwitch"),
    autoRecordState: $("autoRecordState"),
    rhinoStatusLabel: $("rhinoStatusLabel"),
    rhinoPopover: $("rhinoPopover"),
    rhinoPopoverBadge: $("rhinoPopoverBadge"),
    rhinoPopoverVersion: $("rhinoPopoverVersion"),
    rhinoPopoverDoc: $("rhinoPopoverDoc"),
    rhinoModifiedRow: $("rhinoModifiedRow"),
    refreshHealthBtn: $("refreshHealthBtn"),
    switchProjectBtn: $("switchProjectBtn"),
    switchProjectLabel: $("switchProjectLabel"),

    // 顶级视图
    viewWelcome: $("viewWelcome"),
    viewFiles: $("viewFiles"),
    viewMilestones: $("viewMilestones"),
    viewCheckouts: $("viewCheckouts"),

    // 欢迎页
    backToWorkspaceBtn: $("backToWorkspaceBtn"),
    welcomeOfflineNotice: $("welcomeOfflineNotice"),
    refreshRecentBtn: $("refreshRecentBtn"),
    recentWorkspacesList: $("recentWorkspacesList"),
    openWsForm: $("openWsForm"),
    openWsPathInput: $("openWsPathInput"),
    pickOpenWsBtn: $("pickOpenWsBtn"),
    openWsSubmitBtn: $("openWsSubmitBtn"),
    initWsForm: $("initWsForm"),
    initWsNameInput: $("initWsNameInput"),
    initWsRootInput: $("initWsRootInput"),
    pickInitWsRootBtn: $("pickInitWsRootBtn"),
    initWsCreateZones: $("initWsCreateZones"),
    initWsSubmitBtn: $("initWsSubmitBtn"),

    // 文件目录视图（Level 1）
    filesOfflineBanner: $("filesOfflineBanner"),
    filesBannerStarting: $("filesBannerStarting"),
    filesBannerTimeout: $("filesBannerTimeout"),
    filesBannerOffline: $("filesBannerOffline"),
    filesBannerRetryBtn: $("filesBannerRetryBtn"),
    filesDirectoryView: $("filesDirectoryView"),
    dirBreadcrumbs: $("dirBreadcrumbs"),
    dirZonePill: $("dirZonePill"),
    dirViewListBtn: $("dirViewListBtn"),
    dirViewGalleryBtn: $("dirViewGalleryBtn"),
    openMkdirModalBtn: $("openMkdirModalBtn"),
    refreshDirBtn: $("refreshDirBtn"),
    dirMilestoneBanner: $("dirMilestoneBanner"),
    dirMilestoneBannerText: $("dirMilestoneBannerText"),
    dirRenameBanner: $("dirRenameBanner"),
    dirRenameTitle: $("dirRenameTitle"),
    dirRenameDesc: $("dirRenameDesc"),
    dirRenameList: $("dirRenameList"),
    dirListCard: $("dirListCard"),
    dirSummaryText: $("dirSummaryText"),
    dirQuickPills: $("dirQuickPills"),
    dirTableBody: $("dirTableBody"),
    dirGallerySection: $("dirGallerySection"),
    dirGalleryGrid: $("dirGalleryGrid"),
    dirReadmeCard: $("dirReadmeCard"),
    dirReadmeTitle: $("dirReadmeTitle"),
    openReadmeDetailBtn: $("openReadmeDetailBtn"),
    dirReadmeBody: $("dirReadmeBody"),

    // 文件详情视图（Level 2）
    filesDetailView: $("filesDetailView"),
    detailBackToDirBtn: $("detailBackToDirBtn"),
    detailBreadcrumbs: $("detailBreadcrumbs"),
    refreshDetailBtn: $("refreshDetailBtn"),
    detailLoadingCard: $("detailLoadingCard"),
    detailUnavailableModel: $("detailUnavailableModel"),

    // Case A：已追踪模型
    detailTrackedModel: $("detailTrackedModel"),
    tmFileName: $("tmFileName"),
    tmHeadBadge: $("tmHeadBadge"),
    tmDirtyPill: $("tmDirtyPill"),
    tmMetaSub: $("tmMetaSub"),
    tmOpenRhinoBtn: $("tmOpenRhinoBtn"),
    tmRecordBtn: $("tmRecordBtn"),
    pendingRestoreSection: $("pendingRestoreSection"),
    tmCheckoutBadge: $("tmCheckoutBadge"),
    tmPaneHistory: $("tmPaneHistory"),
    tmPaneCompare: $("tmPaneCompare"),
    tmPaneCheckouts: $("tmPaneCheckouts"),

    tmVersionCountPill: $("tmVersionCountPill"),
    tmVersionList: $("tmVersionList"),
    tmLargePreviewStage: $("tmLargePreviewStage"),
    tmPreviewVerId: $("tmPreviewVerId"),
    tmPreviewHeadTag: $("tmPreviewHeadTag"),
    tmPreviewMessage: $("tmPreviewMessage"),
    tmPreviewMetaLine: $("tmPreviewMetaLine"),
    tmOpenVersionRhinoBtn: $("tmOpenVersionRhinoBtn"),
    tmUseAsRestoreSourceBtn: $("tmUseAsRestoreSourceBtn"),
    tmStatsGrid: $("tmStatsGrid"),
    tmTechContent: $("tmTechContent"),
    tmCachedLayersList: $("tmCachedLayersList"),
    tmParentChangesTitle: $("tmParentChangesTitle"),
    tmParentChanges: $("tmParentChanges"),
    tmDeferredIndex: $("tmDeferredIndex"),
    tmBuildLayerIndexBtn: $("tmBuildLayerIndexBtn"),
    tmBuildMissingIndexesBtn: $("tmBuildMissingIndexesBtn"),

    compareWorkingOfflineHint: $("compareWorkingOfflineHint"),
    compareRestoreOfflineHint: $("compareRestoreOfflineHint"),
    compareOldSelect: $("compareOldSelect"),
    compareNewSelect: $("compareNewSelect"),
    compareUnitsBadge: $("compareUnitsBadge"),
    runCompareLayersBtn: $("runCompareLayersBtn"),
    compareLayerCount: $("compareLayerCount"),
    compareLayersList: $("compareLayersList"),
    restoreDetailsPanel: $("restoreDetailsPanel"),
    diffLoadingState: $("diffLoadingState"),
    diffContentArea: $("diffContentArea"),
    diffLayerTitle: $("diffLayerTitle"),
    diffLayerRenamePill: $("diffLayerRenamePill"),
    diffSummaryPills: $("diffSummaryPills"),
    filterAllBtn: $("filterAllBtn"),
    filterChangedBtn: $("filterChangedBtn"),
    blockerAlertCard: $("blockerAlertCard"),
    blockerAlertTitle: $("blockerAlertTitle"),
    blockerAlertList: $("blockerAlertList"),
    safeBlockBanner: $("safeBlockBanner"),
    safeBlockBannerText: $("safeBlockBannerText"),
    diffObjectsTbody: $("diffObjectsTbody"),
    diffTechContent: $("diffTechContent"),
    restorePlanTitle: $("restorePlanTitle"),
    restorePlanSub: $("restorePlanSub"),
    stageRestoreBtn: $("stageRestoreBtn"),

    tmCheckoutsList: $("tmCheckoutsList"),
    tmCheckoutForm: $("tmCheckoutForm"),
    tmCheckoutLayerPicker: $("tmCheckoutLayerPicker"),
    tmCheckoutLayerList: $("tmCheckoutLayerList"),
    tmCheckoutLayerCustom: $("tmCheckoutLayerCustom"),
    tmCheckoutLayerCustomInput: $("tmCheckoutLayerCustomInput"),
    tmToggleCustomLayerBtn: $("tmToggleCustomLayerBtn"),
    tmCheckoutStructureInput: $("tmCheckoutStructureInput"),
    tmCheckoutStructureBadge: $("tmCheckoutStructureBadge"),
    tmCheckoutOwnerInput: $("tmCheckoutOwnerInput"),
    tmCheckoutSubmitBtn: $("tmCheckoutSubmitBtn"),
    tmCheckoutOfflineHint: $("tmCheckoutOfflineHint"),

    // Case B：未追踪模型
    detailUntrackedModel: $("detailUntrackedModel"),
    utRenameCard: $("utRenameCard"),
    utRenameList: $("utRenameList"),
    utFileName: $("utFileName"),
    utFileMeta: $("utFileMeta"),
    utOpenRhinoBtn: $("utOpenRhinoBtn"),
    utTrackForm: $("utTrackForm"),
    utOwnerInput: $("utOwnerInput"),
    utMessageInput: $("utMessageInput"),
    utTrackSubmitBtn: $("utTrackSubmitBtn"),
    utOfflineHint: $("utOfflineHint"),

    // Case C：阶段归档模型
    detailArchivedModel: $("detailArchivedModel"),
    amFileName: $("amFileName"),
    amMilestoneBadge: $("amMilestoneBadge"),
    amVersionBadge: $("amVersionBadge"),
    amMetaSub: $("amMetaSub"),
    amJumpWorkingBtn: $("amJumpWorkingBtn"),
    amOpenRhinoBtn: $("amOpenRhinoBtn"),
    amPreviewStage: $("amPreviewStage"),
    amVersionMessage: $("amVersionMessage"),
    amVersionTime: $("amVersionTime"),
    amStatsGrid: $("amStatsGrid"),
    amLayersList: $("amLayersList"),

    // Case D：分区外模型
    detailOutsideModel: $("detailOutsideModel"),
    omFileName: $("omFileName"),
    omFileMeta: $("omFileMeta"),
    omOpenRhinoBtn: $("omOpenRhinoBtn"),

    // Case S1：已纳管 Grasshopper 脚本
    detailTrackedScript: $("detailTrackedScript"),
    tsFileName: $("tsFileName"),
    tsFormatPill: $("tsFormatPill"),
    tsHeadBadge: $("tsHeadBadge"),
    tsDirtyPill: $("tsDirtyPill"),
    tsMetaSub: $("tsMetaSub"),
    tsOpenGhBtn: $("tsOpenGhBtn"),
    tsRecordBtn: $("tsRecordBtn"),
    tsPendingRestoreSection: $("tsPendingRestoreSection"),
    tsPaneHistory: $("tsPaneHistory"),
    tsPaneCompare: $("tsPaneCompare"),
    tsVersionCountPill: $("tsVersionCountPill"),
    tsVersionList: $("tsVersionList"),
    tsLargePreviewStage: $("tsLargePreviewStage"),
    tsPreviewVerId: $("tsPreviewVerId"),
    tsPreviewHeadTag: $("tsPreviewHeadTag"),
    tsPreviewMessage: $("tsPreviewMessage"),
    tsPreviewMetaLine: $("tsPreviewMetaLine"),
    tsUseAsRestoreSourceBtn: $("tsUseAsRestoreSourceBtn"),
    tsStatsGrid: $("tsStatsGrid"),
    tsTechContent: $("tsTechContent"),
    tsParamDirtyTag: $("tsParamDirtyTag"),
    tsParamPanelSubtitle: $("tsParamPanelSubtitle"),
    tsParamSourceToggle: $("tsParamSourceToggle"),
    tsSourceSnapshotBtn: $("tsSourceSnapshotBtn"),
    tsSourceWorkingBtn: $("tsSourceWorkingBtn"),
    tsParamFilterBtn: $("tsParamFilterBtn"),
    tsParamEmptyNote: $("tsParamEmptyNote"),
    tsParamEmptyNoteText: $("tsParamEmptyNoteText"),
    tsParamTableBody: $("tsParamTableBody"),

    scriptCompareOldSelect: $("scriptCompareOldSelect"),
    scriptCompareNewSelect: $("scriptCompareNewSelect"),
    runScriptDiffBtn: $("runScriptDiffBtn"),
    scriptDiffEmptyState: $("scriptDiffEmptyState"),
    scriptDiffLoadingState: $("scriptDiffLoadingState"),
    scriptDiffContentArea: $("scriptDiffContentArea"),
    scriptDiffSummaryPills: $("scriptDiffSummaryPills"),
    scriptDiffFilterSmartBtn: $("scriptDiffFilterSmartBtn"),
    scriptDiffFilterChangedBtn: $("scriptDiffFilterChangedBtn"),
    scriptDiffFilterAllBtn: $("scriptDiffFilterAllBtn"),
    scriptDiffSelectAllCb: $("scriptDiffSelectAllCb"),
    scriptDiffSelectedHint: $("scriptDiffSelectedHint"),
    scriptDiffParamsTbody: $("scriptDiffParamsTbody"),
    scriptDiffTopologyPills: $("scriptDiffTopologyPills"),
    scriptDiffGroupsList: $("scriptDiffGroupsList"),
    scriptRestoreModeParamsCard: $("scriptRestoreModeParamsCard"),
    scriptRestoreModeFullCard: $("scriptRestoreModeFullCard"),
    scriptRestoreModeParams: $("scriptRestoreModeParams"),
    scriptRestoreModeFull: $("scriptRestoreModeFull"),
    scriptRestorePreviewBox: $("scriptRestorePreviewBox"),
    scriptRestorePlanTitle: $("scriptRestorePlanTitle"),
    scriptRestorePlanSub: $("scriptRestorePlanSub"),
    scriptRestorePreviewBtn: $("scriptRestorePreviewBtn"),
    scriptRestoreStageBtn: $("scriptRestoreStageBtn"),

    // Case S2：未纳管脚本
    detailUntrackedScript: $("detailUntrackedScript"),
    utsRenameCard: $("utsRenameCard"),
    utsRenameList: $("utsRenameList"),
    utsFileName: $("utsFileName"),
    utsFormatPill: $("utsFormatPill"),
    utsFileMeta: $("utsFileMeta"),
    utsOpenGhBtn: $("utsOpenGhBtn"),
    utsStatsGrid: $("utsStatsGrid"),
    utsTrackForm: $("utsTrackForm"),
    utsOwnerInput: $("utsOwnerInput"),
    utsMessageInput: $("utsMessageInput"),
    utsTrackSubmitBtn: $("utsTrackSubmitBtn"),
    utsParamSection: $("utsParamSection"),
    utsParamFilterBtn: $("utsParamFilterBtn"),
    utsParamEmptyNote: $("utsParamEmptyNote"),
    utsParamEmptyNoteText: $("utsParamEmptyNoteText"),
    utsParamTableBody: $("utsParamTableBody"),

    // Case S3：阶段归档脚本
    detailArchivedScript: $("detailArchivedScript"),
    asFileName: $("asFileName"),
    asMilestoneBadge: $("asMilestoneBadge"),
    asVersionBadge: $("asVersionBadge"),
    asMetaSub: $("asMetaSub"),
    asJumpWorkingBtn: $("asJumpWorkingBtn"),
    asOpenGhBtn: $("asOpenGhBtn"),
    asPreviewStage: $("asPreviewStage"),
    asVersionMessage: $("asVersionMessage"),
    asVersionTime: $("asVersionTime"),
    asStatsGrid: $("asStatsGrid"),
    asParamFilterBtn: $("asParamFilterBtn"),
    asParamEmptyNote: $("asParamEmptyNote"),
    asParamEmptyNoteText: $("asParamEmptyNoteText"),
    asParamTableBody: $("asParamTableBody"),

    // Case S4：分区外脚本
    detailOutsideScript: $("detailOutsideScript"),
    osFileName: $("osFileName"),
    osFormatPill: $("osFormatPill"),
    osFileMeta: $("osFileMeta"),
    osOpenGhBtn: $("osOpenGhBtn"),
    osStatsGrid: $("osStatsGrid"),
    osParamSection: $("osParamSection"),
    osParamFilterBtn: $("osParamFilterBtn"),
    osParamEmptyNote: $("osParamEmptyNote"),
    osParamEmptyNoteText: $("osParamEmptyNoteText"),
    osParamTableBody: $("osParamTableBody"),

    // Case E：图片文件
    detailImageFile: $("detailImageFile"),
    imgFileName: $("imgFileName"),
    imgFileMeta: $("imgFileMeta"),
    imgCounterPill: $("imgCounterPill"),
    imgPrevBtn: $("imgPrevBtn"),
    imgNextBtn: $("imgNextBtn"),
    imgViewerStage: $("imgViewerStage"),
    imgViewerEl: $("imgViewerEl"),

    // Case F：文本/Markdown 文件
    detailTextFile: $("detailTextFile"),
    txtFileName: $("txtFileName"),
    txtFileMeta: $("txtFileMeta"),
    txtMdToggle: $("txtMdToggle"),
    txtModeRenderedBtn: $("txtModeRenderedBtn"),
    txtModeRawBtn: $("txtModeRawBtn"),
    txtCopyBtn: $("txtCopyBtn"),
    txtTruncatedBanner: $("txtTruncatedBanner"),
    txtRenderedBody: $("txtRenderedBody"),
    txtRawBody: $("txtRawBody"),

    // Case G：通用文件
    detailGenericFile: $("detailGenericFile"),
    gfFileName: $("gfFileName"),
    gfExtPill: $("gfExtPill"),
    gfFileMeta: $("gfFileMeta"),
    gfRelPath: $("gfRelPath"),
    gfSize: $("gfSize"),
    gfMtime: $("gfMtime"),

    // 视图 2：阶段归档
    refreshMilestonesBtn: $("refreshMilestonesBtn"),
    milestonesCreateBtn: $("milestonesCreateBtn"),
    milestonesList: $("milestonesList"),

    // 视图 3：全项目协作签出
    refreshAllCheckoutsBtn: $("refreshAllCheckoutsBtn"),
    allCheckoutsOfflineBanner: $("allCheckoutsOfflineBanner"),
    allCheckoutsList: $("allCheckoutsList"),

    // 弹窗
    mkdirModal: $("mkdirModal"),
    mkdirForm: $("mkdirForm"),
    mkdirNameInput: $("mkdirNameInput"),
    mkdirParentHint: $("mkdirParentHint"),
    mkdirSubmitBtn: $("mkdirSubmitBtn"),

    recordModal: $("recordModal"),
    recordForm: $("recordForm"),
    recordModelHint: $("recordModelHint"),
    recordOwnerInput: $("recordOwnerInput"),
    recordMessageInput: $("recordMessageInput"),
    recordErrorBox: $("recordErrorBox"),
    recordErrorTitle: $("recordErrorTitle"),
    recordErrorMsg: $("recordErrorMsg"),
    recordSubmitBtn: $("recordSubmitBtn"),

    applyRestoreModal: $("applyRestoreModal"),
    applyRestoreForm: $("applyRestoreForm"),
    applyRestoreSummary: $("applyRestoreSummary"),
    applyRestoreSafetyNote: $("applyRestoreSafetyNote"),
    applyRestoreOwnerInput: $("applyRestoreOwnerInput"),
    confirmApplyRestoreBtn: $("confirmApplyRestoreBtn"),

    discardRestoreModal: $("discardRestoreModal"),
    discardRestoreDesc: $("discardRestoreDesc"),
    confirmDiscardRestoreBtn: $("confirmDiscardRestoreBtn"),

    expandCheckoutModal: $("expandCheckoutModal"),
    expandCheckoutModalTitle: $("expandCheckoutModalTitle"),
    expandCheckoutForm: $("expandCheckoutForm"),
    expandCheckoutSummary: $("expandCheckoutSummary"),
    expandCheckoutLoading: $("expandCheckoutLoading"),
    expandCheckoutPicker: $("expandCheckoutPicker"),
    expandCheckoutLayerList: $("expandCheckoutLayerList"),
    expandCheckoutStructureInput: $("expandCheckoutStructureInput"),
    expandCheckoutStructureBadge: $("expandCheckoutStructureBadge"),
    expandCheckoutOfflineHint: $("expandCheckoutOfflineHint"),
    expandCheckoutErrorBox: $("expandCheckoutErrorBox"),
    expandCheckoutErrorTitle: $("expandCheckoutErrorTitle"),
    expandCheckoutErrorMessage: $("expandCheckoutErrorMessage"),
    expandCheckoutErrorHint: $("expandCheckoutErrorHint"),
    expandCheckoutSubmitBtn: $("expandCheckoutSubmitBtn"),

    checkinModal: $("checkinModal"),
    checkinForm: $("checkinForm"),
    checkinTargetSummary: $("checkinTargetSummary"),
    checkinMessageInput: $("checkinMessageInput"),
    checkinErrorBox: $("checkinErrorBox"),
    checkinErrorTitle: $("checkinErrorTitle"),
    checkinErrorList: $("checkinErrorList"),
    checkinErrorHint: $("checkinErrorHint"),
    checkinOpenCopyBtn: $("checkinOpenCopyBtn"),
    checkinSubmitBtn: $("checkinSubmitBtn"),

    releaseModal: $("releaseModal"),
    releaseConfirmDesc: $("releaseConfirmDesc"),
    confirmReleaseBtn: $("confirmReleaseBtn"),

    milestoneModal: $("milestoneModal"),
    milestoneForm: $("milestoneForm"),
    msNameInput: $("msNameInput"),
    msNoteInput: $("msNoteInput"),
    msDirtySummaryBox: $("msDirtySummaryBox"),
    msDirtyTitle: $("msDirtyTitle"),
    msDirtyCountPill: $("msDirtyCountPill"),
    msDirtyList: $("msDirtyList"),
    msAutoRecordDirty: $("msAutoRecordDirty"),
    msDirtyOfflineNote: $("msDirtyOfflineNote"),
    msOwnerInput: $("msOwnerInput"),
    msErrorBox: $("msErrorBox"),
    msErrorMsg: $("msErrorMsg"),
    msSubmitBtn: $("msSubmitBtn"),

    lightboxModal: $("lightboxModal"),
    lightboxTitle: $("lightboxTitle"),
    lightboxImg: $("lightboxImg"),

    toastContainer: $("toastContainer"),
  };

  function getRememberedOwner() {
    try {
      return localStorage.getItem(STORAGE_OWNER_KEY) || "本机设计师";
    } catch (_) {
      return "本机设计师";
    }
  }

  function rememberOwner(owner) {
    const clean = (owner || "").trim();
    if (!clean) return;
    try {
      localStorage.setItem(STORAGE_OWNER_KEY, clean);
    } catch (_) {}
  }

  function loadSavedDirViewMode() {
    try {
      const val = localStorage.getItem(STORAGE_DIR_VIEW_KEY);
      return val === "gallery" ? "gallery" : "list";
    } catch (_) {
      return "list";
    }
  }

  function saveDirViewMode(mode) {
    try {
      localStorage.setItem(STORAGE_DIR_VIEW_KEY, mode);
    } catch (_) {}
  }

export {
  $, GEOMETRY_LABELS, LAYER_STRUCTURE_ID, PARAM_TYPE_LABELS, UNIT_LABELS, ZONE_META, dom,
  getRememberedOwner, rememberOwner, saveDirViewMode, state,
};
