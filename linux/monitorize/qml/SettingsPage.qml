import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Basic as Basic
import QtQuick.Layouts

Item {
    id: page
    objectName: "startupSettingsPage"
    readonly property bool compact: width < 640
    readonly property bool canStartAtBoot: bootStatus.enabled === true
        || (bootStatus.available && bootStatus.supported && bootStatus.live_available === true)
    readonly property int startupMode: bootStatus.enabled === true ? 2 : (settingsAutostartEnabled ? 1 : 0)
    property bool settingsLoading: true
    property bool settingsMinimizeToTray: false
    property bool settingsAutostartEnabled: false
    property string settingsError: ""
    property string startupNotice: ""
    property var startupFeedbackData: ({})
    readonly property string startupError: settingsError || startupFeedbackData.error || ""
    property bool savingTimeout: false
    property string timeoutNotice: ""
    property bool timeoutFailed: false
    property int savedTimeout: 20
    property bool startupCleanupPending: false
    property int pendingBootAction: -1
    property int loginAfterBootDisable: -1
    property string sunshineResetMessage: ""
    property bool sunshineResetSucceeded: false
    property var bootStatus: ({available: false, enabled: false, supported: false})
    function showVkmsSettings() {
        let view = pageScroll.contentItem
        view.contentY = Math.max(0, Math.min(vkmsCard.y, view.contentHeight - view.height))
    }
    function startupResultMessage(result) {
        if (!result.success) return ""
        if (result.primary_display_setting)
            return "Login-screen display choice saved for the next boot. Desktop streaming is unchanged."
        if (result.activated)
            return result.pairing_required ? result.message : "Remote login enabled. Available now and after future boots."
        return result.message || "Startup settings saved."
    }
    function refreshStartup() {
        bootStatus = backend.getRemoteLoginSetupStatus()
        startupFeedbackData = backend.startupFeedback()
        settingsLoading = true
        settingsAutostartEnabled = backend.isAutostartEnabled()
        savedTimeout = backend.getDisplayIdleTimeout()
        displayTimeout.value = savedTimeout
        settingsLoading = false
    }
    StackView.onActivated: {
        refreshStartup()
        backend.refreshVkmsManagement()
        backend.refreshVkmsVersionStatus()
    }
    Component.onCompleted: loadAppSettings()
    function loadAppSettings() {
        settingsLoading = true
        let gen = backend.loadGeneralSettings()
        settingsMinimizeToTray = gen["minimize_to_tray"] !== undefined ? gen["minimize_to_tray"] : false
        settingsAutostartEnabled = backend.isAutostartEnabled()
        minimizeTrayCheck.checked = settingsMinimizeToTray
        settingsError = ""
        settingsLoading = false
        refreshStartup()
    }

    Connections {
        target: backend
        function onRemoteLoginRepairOptionsReady(result) {
            page.bootStatus = Object.assign({}, page.bootStatus, result)
        }
        function onRemoteLoginSetupFinished(result) {
            if (result.repair) {
                page.settingsError = result.success ? "" : (result.message || "Remote-login repair failed.")
                page.startupNotice = result.success ? result.message : ""
                page.refreshStartup()
                if (result.success && !result.request_completed && page.pendingBootAction >= 0) {
                    let requested = page.pendingBootAction === 1
                    Qt.callLater(function() { backend.configureRemoteLogin(requested) })
                }
                if (result.cancelled) {
                    page.pendingBootAction = -1
                    page.loginAfterBootDisable = -1
                }
                if (result.success && result.request_completed) {
                    if (!page.bootStatus.enabled && page.loginAfterBootDisable >= 0) {
                        let error = backend.setAutostartEnabled(page.loginAfterBootDisable === 1)
                        if (error.length > 0) page.settingsError = error
                        page.refreshStartup()
                    }
                    page.pendingBootAction = -1
                    page.loginAfterBootDisable = -1
                }
                return
            }
            if (result.timeout_setting) {
                page.savingTimeout = false
                page.timeoutFailed = !result.success
                page.timeoutNotice = result.message || (result.success ? "Disconnect timer saved." : "Could not save the disconnect timer.")
                page.refreshStartup()
                return
            }
            page.startupCleanupPending = result.cleanup_pending === true
            page.settingsError = result.success ? "" : (result.message || "Startup setup failed.")
            page.startupNotice = page.startupResultMessage(result)
            page.refreshStartup()
            if (result.success && !page.bootStatus.enabled && page.loginAfterBootDisable >= 0) {
                let error = backend.setAutostartEnabled(page.loginAfterBootDisable === 1)
                if (error.length > 0) page.settingsError = error
                page.refreshStartup()
            }
            if (result.success || result.cancelled) {
                page.pendingBootAction = -1
                page.loginAfterBootDisable = -1
            }
        }
    }

    function saveAppSettings() {
        if (settingsLoading) return
        settingsMinimizeToTray = minimizeTrayCheck.checked
        backend.saveGeneralSettings(settingsMinimizeToTray)
    }

    function selectStartupMode(mode) {
        if (settingsLoading || backend.remoteLoginSetupBusy || (startupMode === mode && !startupError)) return
        settingsError = ""
        startupNotice = ""
        startupFeedbackData = ({})
        if (mode === 2 || bootStatus.enabled === true) {
            loginAfterBootDisable = mode === 2 ? -1 : mode
            pendingBootAction = mode === 2 ? 1 : 0
            backend.queueBootStartupChange(mode === 2)
        } else {
            settingsError = backend.setAutostartEnabled(mode === 1)
            refreshStartup()
        }
    }

    readonly property int startupIndicatorInset: 6

    component StartupChoice: Basic.RadioButton {
        id: choice
        leftPadding: page.startupIndicatorInset
        required property int mode
        Layout.fillWidth: true
        Layout.minimumWidth: 0
        autoExclusive: false
        checkable: false
        checked: page.startupMode === mode
        enabled: !backend.remoteLoginSetupBusy && (mode !== 2 || page.canStartAtBoot)
        hoverEnabled: true
        indicator: Rectangle {
            objectName: "startupRadioIndicator"
            implicitWidth: 16
            implicitHeight: 16
            x: choice.leftPadding
            y: (choice.height - height) / 2
            radius: width / 2
            color: theme.surface
            border.width: choice.visualFocus ? 2 : 1
            border.color: !choice.enabled ? theme.border : choice.checked || choice.visualFocus
                ? theme.accent : theme.textSecondary
            Rectangle {
                anchors.centerIn: parent
                width: 8
                height: 8
                radius: width / 2
                color: choice.enabled ? theme.accent : theme.textMuted
                visible: choice.checked
            }
        }
        contentItem: Text {
            leftPadding: choice.indicator.width + choice.spacing
            text: choice.text
            color: choice.enabled ? theme.textPrimary : theme.textMuted
            font.pixelSize: 14
            wrapMode: Text.WordWrap
            verticalAlignment: Text.AlignVCenter
        }
        Accessible.checked: checked
        onClicked: page.selectStartupMode(mode)
    }

    ScrollView {
        id: pageScroll
        objectName: "settingsScrollView"
        anchors.fill: parent
        clip: true
        rightPadding: 28
        contentWidth: availableWidth
        ColumnLayout {
            width: pageScroll.availableWidth; spacing: 18
            SectionCard {
                collapsible: false
                title: "GENERAL"; symbol: "settings"; Layout.fillWidth: true
                RowLayout {
                    Layout.fillWidth: true
                    Text { text: "Theme"; color: theme.textPrimary; font.pixelSize: 13 }
                    spacing: 12
                    CustomComboBox {
                        objectName: "themeModeCombo"
                        Layout.preferredWidth: 180
                        Layout.minimumWidth: 0
                        model: ["System", "Light", "Dark"]
                        currentIndex: backend ? ["system", "light", "dark"].indexOf(backend.themeMode) : 0
                        onActivated: backend.setThemeMode(["system", "light", "dark"][currentIndex])
                    }
                    Item { Layout.fillWidth: true }
                }
                CustomCheckBox {
                    objectName: "systemAccentCheck"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: "Use system accent color"
                    checked: backend ? backend.useSystemAccent : false
                    keepCheckedBlue: true
                    onClicked: backend.setUseSystemAccent(checked)
                }
                CustomCheckBox {
                    keepCheckedBlue: true
                    id: minimizeTrayCheck; text: "Minimize to tray on close"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    onCheckedChanged: page.saveAppSettings()
                }
                Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: theme.border; Layout.topMargin: 8; Layout.bottomMargin: 8 }
                GridLayout {
                    objectName: "displayIdleTimeoutRow"
                    columns: page.compact ? 3 : 5
                    Layout.fillWidth: true
                    Text { text: "Remove virtual display after disconnect"; color: theme.textPrimary; Layout.fillWidth: true; wrapMode: Text.WordWrap; Layout.row: 0; Layout.column: 0; Layout.columnSpan: page.compact ? 3 : 1 }
                    SpinBox {
                        id: displayTimeout
                        wheelEnabled: false
                        objectName: "displayIdleTimeoutSeconds"
                        Layout.row: page.compact ? 1 : 0
                        Layout.column: page.compact ? 0 : 1
                        from: 1; to: 600; value: 20; editable: true
                        enabled: !backend.remoteLoginSetupBusy
                        implicitWidth: 76
                        implicitHeight: 42
                        leftPadding: 6
                        rightPadding: 28
                        opacity: enabled ? 1.0 : 0.45
                        contentItem: TextInput {
                            text: displayTimeout.textFromValue(displayTimeout.value, displayTimeout.locale)
                            color: theme.cardTextPrimary
                            selectionColor: theme.accent
                            selectedTextColor: theme.buttonText
                            font.pixelSize: 13
                            font.weight: Font.DemiBold
                            horizontalAlignment: TextInput.AlignHCenter
                            verticalAlignment: TextInput.AlignVCenter
                            readOnly: !displayTimeout.editable
                            validator: displayTimeout.validator
                            inputMethodHints: Qt.ImhDigitsOnly
                            selectByMouse: true
                        }
                        background: Rectangle {
                            color: theme.surface
                            border.color: (displayTimeout.activeFocus || displayTimeout.contentItem.activeFocus) ? theme.accent : (displayTimeout.hovered ? theme.borderHover : theme.border)
                            radius: theme.controlRadius
                        }
                        down.indicator: Rectangle {
                            x: displayTimeout.width - width - 1
                            y: 1 + height
                            width: 26; height: (displayTimeout.height - 2) / 2
                            radius: theme.controlRadius
                            color: displayTimeout.down.pressed ? theme.surfaceAlt : (displayTimeout.down.hovered ? theme.borderHover : "transparent")
                            Text {
                                anchors.centerIn: parent
                                text: "▾"; font.pixelSize: 14
                                color: displayTimeout.value > displayTimeout.from ? theme.cardTextPrimary : theme.textMuted
                            }
                        }
                        up.indicator: Rectangle {
                            x: displayTimeout.width - width - 1; y: 1
                            width: 26; height: (displayTimeout.height - 2) / 2
                            radius: theme.controlRadius
                            color: displayTimeout.up.pressed ? theme.surfaceAlt : (displayTimeout.up.hovered ? theme.borderHover : "transparent")
                            Text {
                                anchors.centerIn: parent
                                text: "▴"; font.pixelSize: 14
                                color: displayTimeout.value < displayTimeout.to ? theme.cardTextPrimary : theme.textMuted
                            }
                        }
                    }
                    Text { text: "seconds"; color: theme.textSecondary; Layout.row: page.compact ? 1 : 0; Layout.column: page.compact ? 1 : 2 }
                    CustomButton {
                        id: saveDisplayTimeout
                        objectName: "saveDisplayIdleTimeout"
                        Layout.row: page.compact ? 2 : 0
                        Layout.column: page.compact ? 0 : 3
                        Layout.columnSpan: page.compact ? 3 : 1
                        Layout.fillWidth: page.compact
                        implicitWidth: 80
                        text: page.savingTimeout ? "Saving…" : "Save"
                        enabled: !backend.remoteLoginSetupBusy && displayTimeout.value !== page.savedTimeout
                        onClicked: { page.savingTimeout = true; backend.configureDisplayIdleTimeout(displayTimeout.value) }
                    }
                    StartupHelp { Layout.row: page.compact ? 1 : 0; Layout.column: page.compact ? 2 : 4; helpText: "Remove the virtual display after the last client disconnects. Reconnecting cancels removal.\nApplies to manually started sessions and remote login. Saved changes apply to future disconnects." }
                }
                SelectableMessage {
                    objectName: "timeoutResultMessage"
                    text: page.savingTimeout ? "Saving disconnect timer…" : page.timeoutNotice
                    visible: text.length > 0
                    color: page.timeoutFailed ? theme.errorText : theme.textSecondary
                    Layout.fillWidth: true; wrapMode: Text.WordWrap
                }
            }
            SectionCard {
                collapsible: false
                title: "STARTUP"; symbol: "power"; Layout.fillWidth: true
                StartupChoice {
                    objectName: "manualStartupRadio"
                    mode: 0
                    text: "Start manually"
                }
                StartupChoice {
                    objectName: "loginStartupRadio"
                    mode: 1
                    text: "Start after sign-in"
                }
                StartupChoice {
                    objectName: "bootStartupRadio"
                    mode: 2
                    text: "Start at login screen"
                }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 8
                    CustomCheckBox {
                        id: loginDisplay
                        leftPadding: page.startupIndicatorInset
                        objectName: "loginScreenVirtualDisplayCheck"
                        Layout.fillWidth: true
                        Layout.maximumWidth: implicitWidth
                        text: "Create Virtual Display at Login Screen"
                        Layout.minimumWidth: 0
                        keepCheckedBlue: true
                        checked: page.bootStatus.create_login_virtual_display === true
                        enabled: page.startupMode === 2 && page.bootStatus.login_display_policy_available === true
                            && !backend.remoteLoginSetupBusy
                            && (!page.bootStatus.existing_login_display_only || page.bootStatus.create_login_virtual_display === true)
                        onClicked: {
                            const requested = checked
                            checked = Qt.binding(() => page.bootStatus.create_login_virtual_display === true)
                            backend.configureLoginVirtualDisplay(requested)
                        }
                    }
                    StartupHelp {
                        objectName: "loginScreenVirtualDisplayHelp"
                        hoverOnly: true
                        helpText: "For headless setups with no physical monitor connected. Requires Monitorize VKMS."
                    }
                    Item { Layout.fillWidth: true }
                }
                SelectableMessage {
                    visible: page.startupMode === 2 && page.bootStatus.existing_login_display_only === true
                    text: "This login screen streams an existing physical display."
                    color: theme.textSecondary
                    Layout.fillWidth: true
                }
                SelectableMessage {
                    objectName: "bootStartupStatusMessage"
                    visible: !page.canStartAtBoot
                    text: !page.bootStatus.available || !page.bootStatus.supported
                          ? (page.bootStatus.message || "") : (page.bootStatus.live_message || "Install matching service updates to enable login-screen startup.")
                    color: theme.textSecondary
                    Layout.fillWidth: true
                }
                CustomButton {
                    objectName: "switchRemoteLoginProfile"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: "Transfer Remote Login pairing"
                    visible: page.bootStatus.switch_profile_available === true
                    enabled: !backend.remoteLoginSetupBusy && !backend.sessionBusy
                    onClicked: backend.switchRemoteLoginProfile()
                }
                SelectableMessage {
                    objectName: "remoteLoginRepairExplanation"
                    text: page.bootStatus.repair_message || ""
                    visible: repairRemoteLoginButton.visible
                    Layout.fillWidth: true
                }
                CustomButton {
                    id: repairRemoteLoginButton
                    objectName: "repairRemoteLoginButton"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: "Repair remote login"
                    visible: page.bootStatus.repair_kind === "source" && (!page.bootStatus.available || page.bootStatus.repair_needed || page.settingsError.length > 0)
                    enabled: !backend.remoteLoginSetupBusy && !backend.sessionBusy
                    onClicked: backend.repairRemoteLogin()
                }
                CustomButton {
                    objectName: "resumeRemoteLoginMaintenance"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: "Resume remote-login recovery"
                    visible: page.bootStatus.maintenance_pending === true && page.bootStatus.recovery_available === true
                    enabled: !backend.remoteLoginSetupBusy && !backend.sessionBusy
                    onClicked: backend.recoverRemoteLogin(page.pendingBootAction === 0)
                }
                CustomButton {
                    objectName: "rerunRemoteLoginSetup"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: "Re-run remote-login setup"
                    visible: page.bootStatus.repair_kind !== "source"
                    enabled: !backend.remoteLoginSetupBusy && !backend.sessionBusy && page.startupMode !== 0
                        && page.bootStatus.available && page.bootStatus.supported && page.bootStatus.live_available === true
                    onClicked: {
                        page.pendingBootAction = 1
                        backend.configureRemoteLogin(true)
                    }
                }
                SelectableMessage {
                    objectName: "startupErrorMessage"
                    text: page.startupError; visible: text.length > 0
                    color: theme.errorText; Layout.fillWidth: true; wrapMode: Text.WordWrap
                }
                SelectableMessage {
                    objectName: "startupNoticeText"
                    text: backend.remoteLoginSetupBusy && !page.savingTimeout
                          ? (backend.remoteLoginSetupProgress || "Applying startup settings…")
                          : page.startupNotice || (page.startupMode === 2 && page.startupFeedbackData.restart_pending
                                                   ? "Restart to activate login-screen streaming."
                                                   : page.startupMode === 1 ? "Monitorize is configured to launch in the tray at your next sign-in." : "")
                    visible: text.length > 0
                    color: theme.textSecondary; Layout.fillWidth: true; wrapMode: Text.WordWrap
                }
                CustomButton {
                    text: "Retry display release"
                    visible: page.startupCleanupPending
                    enabled: !backend.remoteLoginSetupBusy
                    onClicked: backend.configureRemoteLogin(false)
                }
            }
            SectionCard {
                collapsible: false
                title: "MISCELLANEOUS"; symbol: "extras"; Layout.fillWidth: true
                SettingsActionRow {
                    title: "Wi-Fi before login"
                    description: "Configure a NetworkManager Wi-Fi profile to connect before desktop login."
                    symbol: "wifi-settings"; actionText: "Configure"
                    Layout.fillWidth: true
                    onClicked: page.StackView.view.push("BootWifiSetupPage.qml")
                }
                SettingsActionRow {
                    title: "Reset Sunshine settings to defaults"
                    description: "Restore Sunshine settings to their default values."
                    symbol: "reset"; actionText: "Reset to defaults"
                    Layout.fillWidth: true
                    actionEnabled: !backend.applyingConfiguration
                    onClicked: sunshineResetDialog.open()
                }
                SelectableMessage {
                    objectName: "sunshineResetResultMessage"
                    text: page.sunshineResetMessage
                    visible: text.length > 0
                    Layout.fillWidth: true; wrapMode: Text.WordWrap
                    color: page.sunshineResetSucceeded ? theme.textSecondary : theme.errorText
                }
                SettingsActionRow {
                    title: "Remove virtual display"
                    description: "Remove Monitorize’s leftover virtual displays."
                    symbol: "display-minus"
                    actionText: backend.virtualDisplayCleanupRunning ? "Removing…" : "Remove display"
                    Layout.fillWidth: true
                    actionEnabled: !backend.sessionBusy && !backend.applyingConfiguration && !backend.systemSetupRunning && !backend.virtualDisplayCleanupRunning
                    onClicked: root.removeStagnantVirtualDisplays()
                }
                SettingsActionRow {
                    visible: backend.sunshineAvailable
                    title: "Clear restore tokens"
                    description: "Delete saved screen-sharing restore tokens."
                    symbol: "document-x"; actionText: "Clear tokens"
                    actionEnabled: !backend.sessionBusy && !backend.applyingConfiguration && !backend.systemSetupRunning
                    Layout.fillWidth: true
                    onClicked: root.clearRestoreTokens()
                }
                CustomButton {
                    text: "Run system setup again"; primary: false; Layout.fillWidth: true
                    onClicked: page.StackView.view.push("SystemSetupPage.qml")
                }
            }
            VkmsManagementCard { id: vkmsCard; Layout.fillWidth: true }
            SectionCard {
                objectName: "projectMonitorizeCard"
                title: "Project Monitorize"
                symbol: "display"
                collapsible: false
                Layout.fillWidth: true
                UpdateVersionLabel {
                    Layout.fillWidth: true
                    status: backend.projectUpdateStatus
                }
                Flow {
                    Layout.fillWidth: true
                    spacing: 8
                    CustomButton {
                        text: "GitHub"
                        primary: false
                        onClicked: Qt.openUrlExternally(backend.projectGitHubUrl)
                    }
                    CustomButton {
                        objectName: "downloadMonitorizeUpdateButton"
                        text: "Download latest version"
                        visible: backend.projectUpdateStatus.state === "available"
                        onClicked: Qt.openUrlExternally(backend.projectUpdateStatus.url)
                    }
                }
            }
        }
    }

    Dialog {
        id: sunshineResetDialog
        parent: Overlay.overlay
        anchors.centerIn: parent
        title: "Reset Sunshine settings?"
        modal: true
        width: Math.min(420, parent.width - 32)
        padding: 20
        header: null
        footer: null
        background: Rectangle { color: theme.surface; border.color: theme.border; radius: theme.cardRadius }
        contentItem: ColumnLayout {
            spacing: 14
            Text {
                text: sunshineResetDialog.title
                color: theme.headingText
                font.pixelSize: 18
                font.weight: Font.DemiBold
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            Text {
                text: "Load Monitorize's default streaming choices for both displays? Use Apply in Configure to restart with these changes. Pairing and saved display layouts will be kept."
                color: theme.textPrimary
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                CustomButton { text: "Cancel"; primary: false; onClicked: sunshineResetDialog.reject() }
                CustomButton { text: "Reset"; onClicked: sunshineResetDialog.accept() }
            }
        }
        onAccepted: {
            let result = backend.resetSunshineSettings()
            page.sunshineResetSucceeded = result["success"] === true
            page.sunshineResetMessage = result["message"] || "Could not reset Sunshine settings"
        }
    }

}
