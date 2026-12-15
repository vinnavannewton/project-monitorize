import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Item {
    id: page
    objectName: "displaySetupPage"
    property string returnPageSource: "DisplaySetupPage.qml"
    property bool loading: true
    property var mirrorOutputs: []
    property bool mirrorOutputsInitialized: false
    property int mirrorRequest: 0
    property bool mirrorRefreshQueued: false
    property string mirrorOutputId: ""
    property var nativeResolutionOptions: ["1280x720 (16:9)", "1280x800 (16:10)", "1920x1080 (16:9)", "1920x1200 (16:10)", "2560x1440 (16:9)", "2560x1600 (16:10)", "3840x2160 (16:9)", "Custom..."]
    property var virtualDisplays: []
    property int extraDisplayBusy: 0
    property int pendingCardDeletion: 0
    property string extraDisplayMessage: ""
    property bool extraDisplaySucceeded: false
    property var displayBehaviorConfig: ({value: "extend", supported: false})
    readonly property var displayBehaviorModes: displayBehaviorConfig.modes
        || (displayBehaviorConfig.supported ? ["extend", "primary", "virtual_only"] : ["extend"])
    ListModel { id: displayModel }

    function displayRow(config) {
        return {
            displayId: Number(config.id),
            modeResolution: String(config.resolution || ""),
            customWidth: String(config.custom_w || ""),
            customHeight: String(config.custom_h || ""),
            refreshRate: String(config.fps || ""),
            customRefresh: String(config.custom_fps || ""),
            clientRequestedSettings: !!config.use_client_display_settings
        }
    }

    function resetDisplayModel() {
        displayModel.clear()
        for (let i = 0; i < virtualDisplays.length; ++i)
            displayModel.append(displayRow(virtualDisplays[i]))
    }
    readonly property bool vkmsSelected: displayType.currentText === "Extend"
        && displayCreator.currentText === "VKMS (Experimental)"
    onVkmsSelectedChanged: backend.checkVkmsUpdate(vkmsSelected)

    function mirrorResolutionLabel() {
        for (let i = 0; i < mirrorOutputs.length; ++i) {
            if (mirrorOutputs[i].id === mirrorOutputId
                    && mirrorOutputs[i].native_width > 0
                    && mirrorOutputs[i].native_height > 0) {
                return mirrorOutputs[i].native_width + "x"
                    + mirrorOutputs[i].native_height + " (display native)"
            }
        }
        return "Display native resolution"
    }

    function refreshMirrorOutputs() {
        if (mirrorRequest !== 0) {
            mirrorRefreshQueued = true
            return
        }
        mirrorRequest = backend.requestMirrorOutputs()
    }

    function applyMirrorOutputs(refreshed) {
        if (mirrorOutputsInitialized
                && JSON.stringify(refreshed) === JSON.stringify(mirrorOutputs)) return
        mirrorOutputsInitialized = true
        mirrorOutputs = refreshed
        let labels = ["Select a monitor…"]
        let selected = 0
        let selectedAutomatically = false
        for (let i = 0; i < mirrorOutputs.length; ++i) {
            labels.push(mirrorOutputs[i].label)
            if (mirrorOutputs[i].id === mirrorOutputId) selected = i + 1
        }
        if (!mirrorOutputId && mirrorOutputs.length === 1) {
            mirrorOutputId = mirrorOutputs[0].id
            selected = 1
            selectedAutomatically = true
        }
        if (mirrorOutputId && selected === 0) {
            labels[0] = "Unavailable: " + mirrorOutputId
        }
        mirrorMonitor.model = labels
        mirrorMonitor.currentIndex = selected
        if (selectedAutomatically) page.saveSettings()
    }

    Connections {
        target: backend
        function onExtraDisplayFinished(displayId, removing, success, message) {
            page.extraDisplayBusy = 0
            page.extraDisplayMessage = message
            page.extraDisplaySucceeded = success
            if (success && removing && page.pendingCardDeletion === displayId)
                page.removeDisplay(displayId)
            page.pendingCardDeletion = 0
        }
        function onMirrorOutputsReady(request, outputs) {
            if (request !== page.mirrorRequest) return
            page.mirrorRequest = 0
            if (displayType.currentText === "Mirror") page.applyMirrorOutputs(outputs)
            if (page.mirrorRefreshQueued) {
                page.mirrorRefreshQueued = false
                if (mirrorPoll.running) page.refreshMirrorOutputs()
            }
        }
        function onMirrorScreensChanged() {
            if (mirrorPoll.running) screenChangeDebounce.restart()
        }
    }

    Timer {
        id: screenChangeDebounce
        interval: 150
        onTriggered: { if (mirrorPoll.running) page.refreshMirrorOutputs() }
    }

    Timer {
        id: mirrorPoll
        interval: 2000; repeat: true
        running: !page.loading && backend.uiVisible && !backend.applyingConfiguration
            && !backend.applyingConfiguration && displayType.currentText === "Mirror"
            && page.StackView.view && page.StackView.view.currentItem === page
        onRunningChanged: {
            if (running) Qt.callLater(function() { if (running) page.refreshMirrorOutputs() })
        }
        onTriggered: page.refreshMirrorOutputs()
    }

    function primaryDisplay() {
        return virtualDisplays.length > 0 ? virtualDisplays[0] : {
            id: 1, resolution: vkmsSelected ? "" : "1920x1080",
            custom_w: "", custom_h: "", fps: vkmsSelected ? "" : "60",
            custom_fps: ""
        }
    }

    function saveDisplayModes() {
        if (!loading && virtualDisplays.length > 0)
            backend.saveVirtualDisplaySettings(virtualDisplays)
    }

    function updateDisplay(index, configuration) {
        if (index < 0 || index >= virtualDisplays.length) return
        let updated = virtualDisplays.slice()
        updated[index] = configuration
        virtualDisplays = updated
        displayModel.set(index, displayRow(configuration))
        if (index === 0) {
            page.saveSettings()
        } else {
            saveDisplayModes()
        }
    }

    function sameDisplayMode(left, right) {
        if (!left || !right) return false
        let keys = ["resolution", "custom_w", "custom_h", "fps", "custom_fps"]
        for (let i = 0; i < keys.length; ++i) {
            let key = keys[i]
            let leftValue = String(left[key] || "")
            let rightValue = String(right[key] || "")
            if (key === "resolution") {
                leftValue = leftValue.split(" ")[0]
                rightValue = rightValue.split(" ")[0]
            }
            if (leftValue !== rightValue) return false
        }
        return true
    }

    function commitAllPendingDisplaySettings() {
        if (loading) return
        let updated = virtualDisplays.slice()
        let hasChanges = false
        for (let i = 0; i < displayRepeater.count; ++i) {
            let card = displayRepeater.itemAt(i)
            if (!card || typeof card.getCurrentMode !== "function" || !card.displayConfig) {
                console.warn("DisplaySetupPage: skipping uninitialized display card at index " + i)
                continue
            }
            let current = card.getCurrentMode()
            if (current && current.resolution && updated[i]
                    && !page.sameDisplayMode(current, updated[i])) {
                updated[i] = Object.assign({}, updated[i], current)
                hasChanges = true
            }
        }
        if (hasChanges) {
            virtualDisplays = updated
            for (let i = 0; i < updated.length; ++i)
                displayModel.set(i, displayRow(updated[i]))
            page.saveSettings()
        }
    }

    function addDisplay() {
        let nextId = virtualDisplays.some(config => config.id === 2)
            ? virtualDisplays.reduce((highest, config) => Math.max(highest, config.id), 2) + 1 : 2
        let configuration = nextId === 2 ? Object.assign({}, primaryDisplay(), {id: 2})
            : {id: nextId, resolution: "1920x1080", fps: "60", use_client_display_settings: false}
        let index = nextId === 2 ? 1 : virtualDisplays.length
        let updated = virtualDisplays.slice()
        updated.splice(index, 0, configuration)
        virtualDisplays = updated
        displayModel.insert(index, displayRow(configuration))
        saveDisplayModes()
    }

    function removeDisplay(displayId) {
        let index = virtualDisplays.findIndex(config => config.id === displayId)
        if (index <= 0) return
        let updated = virtualDisplays.slice()
        updated.splice(index, 1)
        virtualDisplays = updated
        displayModel.remove(index)
        saveDisplayModes()
    }

    function operateExtraDisplay(displayId, configuration, remove, deleteCard) {
        pendingCardDeletion = deleteCard ? displayId : 0
        extraDisplayBusy = displayId
        extraDisplayMessage = ""
        backend.operateExtraDisplay(displayId, configuration, remove, page.vkmsSelected)
    }

    function saveSettings() {
        if (loading) return
        let primary = primaryDisplay()
        let saved = backend.loadDisplaySettings()
        backend.saveDisplaySettings(
            primary.resolution,
            primary.custom_w,
            primary.custom_h,
            primary.fps,
            primary.custom_fps,
            displayType.currentText,
            saved["sunshine_encoder"],
            saved["sunshine_gpu"],
            saved["sunshine_codec"],
            saved["streaming_customized"],
            saved["sunshine_native_pen_touch"],
            saved["enable_audio"],
            page.mirrorOutputId,
            displayCreator.currentText === "VKMS (Experimental)" ? "vkms" : "native"
        )
        saveDisplayModes()
    }

    Component.onCompleted: {
        displayBehaviorConfig = backend.loadDisplayBehavior()
        displayBehavior.currentIndex = Math.max(0, displayBehaviorModes.indexOf(displayBehaviorConfig.value))
        backend.refreshVkmsHelperAvailability()
        let saved = backend.loadDisplaySettings()
        displayType.selectValue(saved["display_type"] || "Extend")
        displayCreator.selectValue(
            backend.vkmsCreatorAvailable && saved["virtual_display_creator"] === "vkms"
                ? "VKMS (Experimental)"
                : "Compositor"
        )
        virtualDisplays = backend.loadVirtualDisplaySettings()
        resetDisplayModel()
        mirrorOutputId = saved["mirror_output"] || ""
        if (displayType.currentText === "Mirror") refreshMirrorOutputs()
        createOnly.checked = backend.streamingBackend === "none"
        loading = false
    }

    Component {
        id: mirrorSunshineActions
        SunshineSettingsButton { instance: 1 }
    }

    ScrollView {
        id: pageScroll
        anchors.fill: parent
        clip: true
        rightPadding: 28
        contentWidth: availableWidth
        ColumnLayout {
            width: pageScroll.availableWidth
            spacing: 14
            SectionCard {
                collapsible: false
                title: "DISPLAY"; symbol: "display"
                headerAction: displayType.currentText === "Mirror" ? mirrorSunshineActions : null
                Layout.fillWidth: true
                enabled: !backend.applyingConfiguration
                GridLayout {
                    Layout.fillWidth: true
                    columns: page.width < 540 ? 1 : 2; columnSpacing: 24; rowSpacing: 12
                    Text { text: "Mode"; color: theme.textSecondary; Layout.preferredWidth: page.width < 540 ? -1 : 145 }
                    ChoiceChips {
                        id: displayType; model: ["Extend", "Mirror"]; chipWidth: page.width < 360 ? 100 : 124
                        disabledValues: createOnly.checked || !backend.sunshineAvailable ? ["Mirror"] : []
                        onActivated: page.saveSettings()
                        onCurrentTextChanged: {
                            if (!page.loading && currentText === "Mirror") page.refreshMirrorOutputs()
                        }
                    }
                    Text {
                        text: "Virtual Display Creator"
                        color: theme.textSecondary
                        visible: displayType.currentText === "Extend" && backend.vkmsCreatorAvailable
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8
                        visible: displayType.currentText === "Extend" && backend.vkmsCreatorAvailable
                        CustomComboBox {
                            id: displayCreator
                            Layout.fillWidth: true
                            model: backend.vkmsCreatorAvailable
                                ? ["Compositor", "VKMS (Experimental)"]
                                : ["Compositor"]
                            onActivated: {
                                if (page.vkmsSelected) {
                                    page.saveSettings()
                                } else {
                                    backend.ensureNativeCompositor()
                                    page.saveSettings()
                                }
                            }
                        }
                        StartupHelp {
                            objectName: "displayCreatorHelp"
                            hoverOnly: true
                            helpText: qsTr("Compositor: Uses your desktop environment to create virtual displays. Supports KDE, GNOME and Hyprland. Streaming starts after sign-in; the login screen is not supported.\n\nVKMS: Works with most desktop environments. Supports login-screen streaming for remote login, with virtual displays for headless use. Requires monitorize-vkms; see the README for desktop compatibility.")
                        }
                    }
                    Text {
                        text: "Display behavior"
                        color: theme.textSecondary
                        visible: displayType.currentText === "Extend" && !createOnly.checked
                    }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 6
                        visible: displayType.currentText === "Extend" && !createOnly.checked
                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8
                            CustomComboBox {
                                id: displayBehavior
                                objectName: "displayBehaviorSelector"
                                Layout.fillWidth: true
                                enabled: page.displayBehaviorModes.length > 1
                                model: page.displayBehaviorModes.map(function(mode) {
                                    return mode === "virtual_only" ? "Virtual displays only"
                                        : mode === "primary" ? "Virtual display as primary" : "Extend"
                                })
                                onActivated: backend.saveDisplayBehavior(page.displayBehaviorModes[currentIndex])
                            }
                            StartupHelp {
                                objectName: "displayBehaviorHelp"
                                hoverOnly: true
                                helpText: page.displayBehaviorModes.length > 1
                                    ? qsTr("Extend: Adds a virtual display alongside your existing displays.\n\nVirtual display as primary: Adds a virtual display and makes it the primary display.\n\nVirtual displays only: Disables existing displays and uses only the virtual displays created by Monitorize.")
                                    : (page.displayBehaviorConfig.reason || qsTr("Only Extend is available for the current display server."))
                            }
                        }
                        Text {
                            objectName: "displayBehaviorNotice"
                            visible: page.displayBehaviorModes.length <= 1
                                && String(page.displayBehaviorConfig.reason || "").length > 0
                            Layout.fillWidth: true
                            wrapMode: Text.WordWrap
                            font.pixelSize: 12
                            color: theme.textMuted
                            text: String(page.displayBehaviorConfig.reason || "")
                        }
                    }
                    Text {
                        visible: page.vkmsSelected && !backend.vkmsHelperAvailable && !backend.vkmsInstallRequired
                        Layout.columnSpan: page.width < 540 ? 1 : 2; Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        color: theme.errorText
                        text: backend.vkmsAvailabilityMessage
                    }
                    VkmsInstallNotice {
                        visible: page.vkmsSelected && !backend.vkmsHelperAvailable && backend.vkmsInstallRequired
                        Layout.columnSpan: page.width < 540 ? 1 : 2; Layout.fillWidth: true
                        message: backend.vkmsAvailabilityMessage
                        installText: "Install monitorize-vkms"
                        onInstallRequested: backend.openMonitorizeVkmsInstallPage()
                    }
                    CustomButton {
                        visible: page.vkmsSelected && !backend.vkmsHelperAvailable
                        text: "Recheck"
                        primary: false
                        onClicked: backend.refreshVkmsHelperAvailability()
                    }
                    Text { text: "Monitor"; color: theme.textSecondary; visible: displayType.currentText === "Mirror" }
                    CustomComboBox {
                        id: mirrorMonitor
                        visible: displayType.currentText === "Mirror"
                        Layout.fillWidth: true
                        model: ["Checking monitors…"]
                        disabledIndex: 0
                        onActivated: {
                            page.mirrorOutputId = currentIndex > 0 ? page.mirrorOutputs[currentIndex - 1].id : ""
                            page.saveSettings()
                        }
                    }
                }
                Repeater {
                    id: displayRepeater
                    model: displayType.currentText === "Extend" ? displayModel : 0
                    delegate: VirtualDisplayModeCard {
                        id: modeCard
                        required property int index
                        required property bool clientRequestedSettings
                        Layout.fillWidth: true
                        displayNumber: displayId
                        displayConfig: ({id: displayId, resolution: modeResolution,
                            custom_w: customWidth, custom_h: customHeight,
                            fps: refreshRate, custom_fps: customRefresh,
                            use_client_display_settings: clientRequestedSettings})
                        clientSettingsAvailable: !createOnly.checked && backend.sunshineAvailable
                        displayOnly: extraDisplay || createOnly.checked
                        canRemove: displayId > 1
                        vkmsSelected: page.vkmsSelected
                        nativeResolutionOptions: page.nativeResolutionOptions
                        vkmsResolutionOptions: backend.vkmsResolutionOptions
                        sunshineEnabled: !backend.applyingConfiguration
                            && !createOnly.checked && backend.sunshineAvailable
                        onConfigurationChanged: function(configuration) {
                            let targetIndex = modeCard.index
                            page.updateDisplay(targetIndex, configuration)
                        }
                        extraDisplayBusy: page.extraDisplayBusy !== 0 || backend.applyingConfiguration
                            || backend.virtualDisplayCleanupRunning
                        outputActive: backend.activeExtraDisplays.indexOf(displayId) >= 0
                        onCreateRequested: page.operateExtraDisplay(displayId, getCurrentMode(), false)
                        onDeactivateRequested: page.operateExtraDisplay(displayId, displayConfig, true)
                        onRemoveRequested: {
                            if (modeCard.displayOnly) page.operateExtraDisplay(displayId, displayConfig, true, true)
                            else page.removeDisplay(displayId)
                        }
                    }
                }
                TextEdit {
                    text: backend.sunshineSettingsMessage
                    visible: text.length > 0
                    Layout.fillWidth: true
                    wrapMode: TextEdit.Wrap
                    color: theme.textSecondary
                    readOnly: true; selectByMouse: true
                }
                SelectableMessage {
                    Layout.fillWidth: true
                    visible: text.length > 0
                    text: page.extraDisplayMessage
                    color: page.extraDisplaySucceeded ? theme.successText : theme.errorText
                }
                AbstractButton {
                    id: addDisplayButton
                    visible: displayType.currentText === "Extend"
                    enabled: !backend.applyingConfiguration
                    Layout.fillWidth: true
                    implicitHeight: 54
                    onClicked: page.addDisplay()
                    background: Rectangle {
                        radius: theme.controlRadius
                        color: addDisplayButton.enabled && addDisplayButton.hovered ? theme.surfaceAlt : "transparent"
                        border.color: theme.borderHover
                    }
                    contentItem: RowLayout {
                        anchors { left: parent.left; right: parent.right; margins: 14 }
                        spacing: 10
                        LineIcon { symbol: "plus"; Layout.preferredWidth: 20; Layout.preferredHeight: 20 }
                        Text { text: "Add Display"; color: addDisplayButton.enabled ? theme.headingText : theme.textMuted; font.pixelSize: 14; font.weight: Font.DemiBold }
                    }
                }
                Loader {
                    Layout.fillWidth: true
                    active: displayType.currentText === "Mirror"
                    sourceComponent: Component {
                        SunshineDisplayCard {
                            instance: 1
                            enabled: !backend.applyingConfiguration && !createOnly.checked && backend.sunshineAvailable
                        }
                    }
                }
            }
            SectionCard {
                title: "ADVANCED"; symbol: "settings"; expanded: false
                Layout.fillWidth: true
                enabled: !backend.applyingConfiguration
                RowLayout {
                    Layout.fillWidth: true
                    CustomCheckBox {
                        id: createOnly; text: "Create virtual display only"
                        enabled: backend.sunshineAvailable; Layout.fillWidth: true
                        onCheckedChanged: {
                            if (page.loading) return
                            if (checked && displayType.currentText === "Mirror") displayType.selectValue("Extend")
                            backend.setStreamingBackend(checked ? "none" : "sunshine")
                            page.saveSettings()
                        }
                    }
                    StartupHelp {
                        objectName: "createOnlyHelp"
                        hoverOnly: true
                        helpText: "Creates the virtual display without starting Monitorize’s streaming backend. Use your preferred streamer instead."
                    }
                    Item { Layout.fillWidth: true }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                Text {
                    text: backend.applyingConfiguration ? backend.configurationMessage
                        : backend.configurationDirty ? (backend.configurationValidationMessage || "Unsaved changes") : backend.configurationRestartRequired ? "Changes saved. Restart streaming to apply." : backend.configurationMessage
                    color: theme.textSecondary
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                }
                CustomButton {
                    objectName: "applyConfigurationButton"
                    text: backend.applyingConfiguration ? "Applying…" : "Apply"
                    enabled: backend.configurationDirty && backend.configurationValid && !backend.applyingConfiguration
                    onClicked: {
                        page.commitAllPendingDisplaySettings()
                        applyConfirmation.open()
                    }
                }
            }
        }
    }
    Dialog {
        id: applyConfirmation
        objectName: "applyConfigurationDialog"
        title: "Restart to apply changes"
        modal: true
        anchors.centerIn: parent
        width: Math.min(440, page.width - 24)
        background: Rectangle { color: theme.surface; border.color: theme.border; radius: theme.cardRadius }
        contentItem: Text {
            text: backend.streamingBackend === "none"
                ? (backend.appliedStreamingBackend === "none"
                    ? "Save these changes? An active display will be recreated."
                    : "The current session will stop and any connected stream will disconnect. Display-only mode will not start Sunshine.")
                : "Restart now to apply your changes, or save them for the next restart. Restarting disconnects any connected stream."
            color: theme.textPrimary
            wrapMode: Text.WordWrap
        }
        onAccepted: backend.applyConfiguration()
        footer: DialogButtonBox {
            CustomButton { objectName: "restartLaterButton"; text: "Restart later"; primary: false; DialogButtonBox.buttonRole: DialogButtonBox.ActionRole; onClicked: { applyConfirmation.close(); backend.saveConfigurationForLater() } }
            CustomButton { text: "Restart"; DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole }
        }
    }

}
