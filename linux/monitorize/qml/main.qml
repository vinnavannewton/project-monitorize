import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: root
    PairingRequestDialog { coordinator: backend.incomingPairing }
    width: 860
    height: 580
    readonly property bool compact: width < 760 || height < 420
    readonly property int contentMargin: compact ? 12 : 28
    readonly property int contentLeft: sidebar.width + contentMargin
    property bool settingsLoading: true
    property bool settingsMinimizeToTray: false
    property bool settingsAutostartEnabled: false
    property string settingsError: ""
    property bool stagnantCleanupSucceeded: false
    property string stagnantCleanupMessage: ""
    property bool restoreTokenClearSucceeded: false
    property string restoreTokenClearMessage: ""
    property string startFailureMessage: "Failed to start stream"
    readonly property bool showGlobalBack: stack.depth > 1 && !backend.isStreaming
        && stack.currentItem !== null && stack.currentItem.objectName !== "bootWifiSetupPage"
    property string selectedPage: "DisplaySetupPage.qml"
    property string highlightedPage: "DisplaySetupPage.qml"
    property bool navHighlightFading: false
    property string pendingNavigation: ""
    property string pendingConfigurationPage: ""
    property string configurationNavigationError: ""
    property bool vkmsSettingsRequested: false
    property var pendingUpdateNotices: []

    function showNextUpdateNotice() {
        if (updateToast.visible || pendingUpdateNotices.length === 0) return
        let notice = pendingUpdateNotices.shift()
        updateToast.product = notice.product
        updateToast.version = notice.version
        updateToast.open()
    }

    function navigationGroup(page) {
        return (page === "DisplaySetupPage.qml" || page === "StreamingPage.qml")
            ? "top" : "bottom"
    }

    function navigationButtonY(page) {
        if (page === "DisplaySetupPage.qml") return navigationColumn.y + configureButton.y
        if (page === "StreamingPage.qml") return navigationColumn.y + sessionButton.y
        return navigationColumn.y + settingsButton.y
    }

    function navigationButtonHeight(page) {
        if (page === "DisplaySetupPage.qml") return configureButton.height
        if (page === "StreamingPage.qml") return sessionButton.height
        return settingsButton.height
    }

    onSelectedPageChanged: {
        if (highlightedPage === selectedPage) return
        if (navigationGroup(highlightedPage) === navigationGroup(selectedPage)) {
            navHighlightFade.stop()
            navHighlightFading = false
            navHighlight.opacity = 1
            highlightedPage = selectedPage
        } else {
            navHighlightFading = true
            navHighlightFade.restart()
        }
    }

    function navigate(page) {
        if (page === selectedPage && stack.depth === 1) {
            pendingNavigation = ""
            configureUnsavedDialog.close()
            return
        }
        if (stack.busy) {
            pendingNavigation = page
            return
        }
        if (configureUnsavedDialog.visible) {
            pendingConfigurationPage = page
            return
        }
        if (stack.currentItem && typeof stack.currentItem.commitAllPendingDisplaySettings === "function") {
            stack.currentItem.commitAllPendingDisplaySettings()
        }
        if (selectedPage === "DisplaySetupPage.qml" && page !== selectedPage && backend.configurationDirty) {
            pendingConfigurationPage = page
            configurationNavigationError = ""
            configureUnsavedDialog.open()
            return
        }
        finishNavigation(page)
    }

    function finishNavigation(page) {
        selectedPage = page
        stack.replace(null, page)
    }

    function showRequestedVkmsSettings() {
        if (vkmsSettingsRequested && stack.currentItem
                && typeof stack.currentItem.showVkmsSettings === "function") {
            vkmsSettingsRequested = false
            Qt.callLater(stack.currentItem.showVkmsSettings)
        }
    }

    function resolveConfigurationNavigation(save) {
        if (backend.applyingConfiguration || !pendingConfigurationPage) return
        configurationNavigationError = ""
        if (save) {
            if (!backend.applyConfiguration()) return
        } else {
            // Old controls must not publish stale edits as they lose focus or close.
            stack.currentItem.loading = true
            if (!backend.discardConfigurationChanges()) {
                stack.currentItem.loading = false
                return
            }
        }
        let destination = pendingConfigurationPage
        stack.currentItem.loading = true
        configureUnsavedDialog.close()
        finishNavigation(destination)
    }

    function showConfigurationDraft() {
        if (stack.busy) {
            draftNavigationTimer.restart()
            return
        }
        pendingNavigation = ""
        selectedPage = "DisplaySetupPage.qml"
        // The backend has replaced the draft; never flush stale controls over it.
        stack.replace(null, "DisplaySetupPage.qml")
    }

    Timer {
        id: draftNavigationTimer
        interval: 80
        onTriggered: showConfigurationDraft()
    }

    function removeStagnantVirtualDisplays() {
        backend.removeStagnantVirtualDisplays()
    }

    function clearRestoreTokens() {
        let result = backend.clearRestoreTokens()
        if (result.pending) return
        restoreTokenClearSucceeded = result["success"] === true
        restoreTokenClearMessage = result["message"] || "No restore tokens were found"
        restoreTokenClearToast.open()
        restoreTokenClearToastTimer.restart()
    }

    Connections {
        target: backend
        function onConfigureDisplayRequestedForDraft() { showConfigurationDraft() }
        function onConfigurationApplyFinished(success, message) {
            if (configureUnsavedDialog.visible && !success) {
                root.configurationNavigationError = message
                return
            }
            root.stagnantCleanupSucceeded = success
            root.stagnantCleanupMessage = message
            stagnantCleanupToast.open()
            stagnantCleanupToastTimer.restart()
        }
    }

    Dialog {
        id: configureUnsavedDialog
        objectName: "configureUnsavedDialog"
        title: "Save configuration changes?"
        modal: true
        focus: true
        closePolicy: Popup.CloseOnEscape
        anchors.centerIn: parent
        width: Math.min(560, root.width - 40)
        height: Math.min(implicitHeight, root.height - 24)
        padding: root.compact ? 12 : 20
        background: Rectangle { color: theme.surface; border.color: theme.border; radius: theme.cardRadius }
        header: Label {
            text: configureUnsavedDialog.title
            color: theme.headingText
            font.pixelSize: 18
            font.weight: Font.DemiBold
            padding: root.compact ? 12 : 20
            bottomPadding: 8
            wrapMode: Text.WordWrap
        }
        contentItem: ScrollView {
            implicitHeight: navigationMessage.implicitHeight
            contentWidth: availableWidth
            clip: true
            ColumnLayout {
                id: navigationMessage
                width: parent.width
                Text {
                    text: "Saving will restart the session to apply your changes. Any connected stream will disconnect."
                    color: theme.textPrimary
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
                Text {
                    text: root.configurationNavigationError || backend.configurationValidationMessage
                    visible: text.length > 0
                    color: theme.errorText
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
            }
        }
        footer: Item {
            implicitHeight: navigationActions.implicitHeight + 28
            GridLayout {
                id: navigationActions
                x: 20
                y: 8
                width: parent.width - 40
                columns: root.compact ? 2 : 3
                columnSpacing: 10
                rowSpacing: 10
                CustomButton {
                    objectName: "saveConfigurationChangesButton"
                    text: "Save changes"
                    enabled: backend.configurationValid && !backend.applyingConfiguration
                    Layout.fillWidth: true
                    onClicked: root.resolveConfigurationNavigation(true)
                }
                CustomButton {
                    objectName: "discardConfigurationChangesButton"
                    text: "Discard changes"; primary: false
                    enabled: !backend.applyingConfiguration
                    Layout.fillWidth: true
                    onClicked: root.resolveConfigurationNavigation(false)
                }
                CustomButton {
                    id: keepConfigurationEditingButton
                    objectName: "keepConfigurationEditingButton"
                    text: "Keep editing"; primary: false
                    Layout.fillWidth: true
                    onClicked: configureUnsavedDialog.reject()
                }
            }
        }
        onOpened: keepConfigurationEditingButton.forceActiveFocus()
        onRejected: root.vkmsSettingsRequested = false
        onClosed: {
            root.pendingConfigurationPage = ""
            root.configurationNavigationError = ""
        }
    }

    Theme {
        id: theme
        mode: backend ? backend.themeMode : "system"
        systemDarkFallback: backend ? backend.systemThemeDark : false
        useSystemAccent: backend ? backend.useSystemAccent : false
        systemAccentColors: backend ? backend.systemAccentColors : ({})
    }

    color: theme.background

    // Session updates must not override the page selected by the user.
    Connections {
        target: backend
        function onVirtualDisplayCleanupFinished(success, message) {
            root.stagnantCleanupSucceeded = success
            root.stagnantCleanupMessage = message
            stagnantCleanupToast.open()
            stagnantCleanupToastTimer.restart()
        }
        function onStreamingStartFailed() {
            if (vkmsRecoveryPopup.visible) return
            root.startFailureMessage = "Failed to start stream"
            startFailedToast.open()
            startFailedToastTimer.restart()
        }
        function onVkmsRecoveryRequired() {
            startFailedToast.close()
            vkmsRecoveryPopup.open()
        }
        function onRemoteLoginSetupBlocked(message) {
            root.startFailureMessage = message
            startFailedToast.open()
            startFailedToastTimer.restart()
        }
        function onStreamingCodecMismatch(message) {
            root.startFailureMessage = message
            startFailedToast.open()
            startFailedToastTimer.restart()
        }
    }

    Component.onCompleted: {
        // QQuickWidget attaches the root to its window after completion.
        Qt.callLater(function() {
            if (backend.systemSetupPending) firstRunSetupPopup.open()
            backend.checkProjectUpdate()
        })
    }

    // --- Main StackView for page navigation ---
    Rectangle {
        id: setupAttention
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.leftMargin: root.contentLeft
        anchors.rightMargin: root.contentMargin
        anchors.topMargin: root.showGlobalBack ? 56 : 20
        visible: backend.systemSetupAttention.length > 0 && !firstRunSetupPopup.visible &&
                 (!stack.currentItem || stack.currentItem.objectName !== "systemSetupPage")
        height: visible ? setupAttentionContent.implicitHeight + 20 : 0
        radius: theme.cardRadius
        color: theme.surface
        border.color: theme.border
        GridLayout {
            id: setupAttentionContent
            columns: root.compact ? 1 : 2
            anchors.fill: parent
            anchors.margins: 10
            Text {
                text: backend.systemSetupAttention
                color: theme.textPrimary
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            CustomButton {
                text: "Review network access"
                enabled: !stack.busy && !backend.systemSetupRunning
                onClicked: stack.push("SystemSetupPage.qml")
            }
        }
    }
    StackView {
        id: stack
        objectName: "mainStack"
        clip: true
        anchors.fill: parent
        anchors.leftMargin: root.contentLeft
        anchors.rightMargin: root.contentMargin
        anchors.topMargin: setupAttention.visible ? setupAttention.y + setupAttention.height + 12 : root.showGlobalBack ? 56 : root.contentMargin
        anchors.bottomMargin: root.compact ? 12 : 20
        initialItem: "DisplaySetupPage.qml"
        onCurrentItemChanged: root.showRequestedVkmsSettings()
        onBusyChanged: {
            if (!busy && root.pendingNavigation) {
                let destination = root.pendingNavigation
                root.pendingNavigation = ""
                Qt.callLater(function() { root.navigate(destination) })
            }
        }

        replaceEnter: Transition {
            PropertyAnimation { property: "opacity"; from: 0; to: 1; duration: 160 }
        }
        replaceExit: Transition {
            PropertyAnimation { property: "opacity"; to: 0; duration: 1 }
        }
        pushEnter: Transition {
            PropertyAnimation { property: "opacity"; from: 0; to: 1; duration: 160 }
        }
        pushExit: Transition {
            PropertyAnimation { property: "opacity"; to: 0; duration: 1 }
        }
        popEnter: Transition {
            PropertyAnimation { property: "opacity"; from: 0; to: 1; duration: 160 }
        }
        popExit: Transition {
            PropertyAnimation { property: "opacity"; to: 0; duration: 1 }
        }
    }

    Rectangle {
        id: sidebar
        width: root.compact ? 56 : 106
        anchors { left: parent.left; top: parent.top; bottom: parent.bottom }
        color: theme.logBoxBackground; border.color: theme.border

        Rectangle {
            id: navHighlight
            x: navigationColumn.x
            width: navigationColumn.width
            y: root.navigationButtonY(root.highlightedPage)
            height: root.navigationButtonHeight(root.highlightedPage)
            radius: theme.controlRadius
            color: theme.buttonBackground
            z: 0

            Behavior on y {
                enabled: !root.navHighlightFading
                NumberAnimation { duration: 260; easing.type: Easing.InOutCubic }
            }
        }

        ColumnLayout {
            id: navigationColumn
            anchors { fill: parent; margins: 8; topMargin: 18; bottomMargin: 14 }
            spacing: 10
            z: 1
            NavigationButton {
                id: configureButton
                compact: root.compact
                label: "Displays"; symbol: "display"; Layout.fillWidth: true
                selected: root.selectedPage === "DisplaySetupPage.qml"
                onClicked: root.navigate("DisplaySetupPage.qml")
            }
            NavigationButton {
                id: sessionButton
                compact: root.compact
                label: "Session"; symbol: "session"; Layout.fillWidth: true
                selected: root.selectedPage === "StreamingPage.qml"
                onClicked: root.navigate("StreamingPage.qml")
            }
            Item { Layout.fillHeight: true }
            NavigationButton {
                id: settingsButton
                compact: root.compact
                label: "Settings"; symbol: "settings"; Layout.fillWidth: true
                selected: root.selectedPage === "SettingsPage.qml"
                onClicked: root.navigate("SettingsPage.qml")
            }
        }
    }

    SequentialAnimation {
        id: navHighlightFade
        NumberAnimation { target: navHighlight; property: "opacity"; to: 0; duration: 110 }
        ScriptAction {
            script: {
                root.highlightedPage = root.selectedPage
                root.navHighlightFading = false
            }
        }
        NumberAnimation { target: navHighlight; property: "opacity"; to: 1; duration: 150 }
    }

    Popup {
        id: startFailedToast
        parent: Overlay.overlay
        x: (parent.width - width) / 2
        y: parent.height - height - 28
        width: Math.min(520, parent.width - 32)
        height: Math.max(48, contentItem.implicitHeight + topPadding + bottomPadding)
        modal: false
        focus: false
        padding: 12
        closePolicy: Popup.NoAutoClose
        background: Rectangle {
            color: "#b91c1c"
            radius: theme.controlRadius
        }
        contentItem: Text {
            text: root.startFailureMessage
            color: "white"
            wrapMode: Text.Wrap
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        onOpened: startFailedToastTimer.restart()
        Timer {
            id: startFailedToastTimer
            interval: 5000
            onTriggered: startFailedToast.close()
        }
    }

    Connections {
        target: backend
        function onUpdateNotice(product, version) {
            root.pendingUpdateNotices.push({product: product, version: version})
            root.showNextUpdateNotice()
        }
        function onRemoteLoginSetupFinished(result) {
            if (result.request_id === recoveryDecision.requestId) recoveryDecision.close()
        }
        function onRecoveryOperationFinished(result) {
            if (result.request_id === recoveryDecision.requestId) recoveryDecision.close()
            if (result.operation === "clear_tokens") {
                root.restoreTokenClearSucceeded = result.success
                root.restoreTokenClearMessage = result.message
                restoreTokenClearToast.open()
                restoreTokenClearToastTimer.restart()
            } else if (result.operation === "vkms_update" && result.success === true && result.reboot_required === true) {
                vkmsUpdateRebootDialog.open()
            } else {
                root.stagnantCleanupSucceeded = result.success
                root.stagnantCleanupMessage = result.message
                stagnantCleanupToast.open()
                stagnantCleanupToastTimer.restart()
            }
            if (result.operation === "host_recovery") {
                vkmsRecoveryPopup.message = result.message
                vkmsRecoveryPopup.rebootRequired = result.reboot_required === true
            }
        }
        function onRecoveryDecisionRequested(request) {
            recoveryDecision.requestId = request.request_id
            recoveryDecision.title = request.title
            recoveryDecision.acceptText = request.accept_text || "Stop and continue"
            recoveryExplanation.text = request.message
            recoveryDecision.open()
        }
    }
    Connections {
        target: backend
        function onVkmsMaintenanceRecoveryRequested(request) {
            vkmsMaintenanceRecovery.requestId = request.request_id
            vkmsMaintenanceExplanation.text = request.message
            vkmsMaintenanceRecovery.open()
        }
    }
    Dialog {
        id: vkmsMaintenanceRecovery
        objectName: "vkmsMaintenanceRecoveryDialog"
        property string requestId: ""
        anchors.centerIn: parent
        width: Math.min(440, root.width - 40)
        title: "Recover VKMS update"
        modal: true
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: standardButton(Dialog.Ok).text = "Recover and retry"
        onAccepted: backend.resolveVkmsMaintenanceRecovery(requestId, true)
        onRejected: backend.resolveVkmsMaintenanceRecovery(requestId, false)
        contentItem: TextArea {
            id: vkmsMaintenanceExplanation
            readOnly: true
            selectByMouse: true
            background: null
            wrapMode: TextEdit.Wrap
            color: theme.textPrimary
        }
    }
    Dialog {
        id: vkmsUpdateRebootDialog
        objectName: "vkmsUpdateRebootDialog"
        anchors.centerIn: parent
        width: Math.min(440, root.width - 40)
        implicitHeight: 164
        title: "Monitorize VKMS updated"
        modal: true
        closePolicy: Popup.NoAutoClose
        standardButtons: Dialog.Ok
        contentItem: Text {
            text: "Please reboot your system to apply the VKMS update."
            wrapMode: Text.WordWrap
            verticalAlignment: Text.AlignVCenter
            color: theme.successText
        }
    }
    Dialog {
        id: recoveryDecision
        objectName: "recoveryDecisionDialog"
        property string requestId: ""
        property string acceptText: "Stop and continue"
        anchors.centerIn: parent
        width: Math.min(440, root.width - 40)
        modal: true
        standardButtons: Dialog.Ok | Dialog.Cancel
        onOpened: standardButton(Dialog.Ok).text = acceptText
        onAccepted: backend.resolveRecoveryDecision(requestId, true)
        onRejected: backend.resolveRecoveryDecision(requestId, false)
        contentItem: TextArea {
            id: recoveryExplanation
            readOnly: true
            selectByMouse: true
            background: null
            wrapMode: TextEdit.Wrap
            color: theme.textPrimary
        }
    }

    Popup {
        id: vkmsRecoveryPopup
        property string message: "Monitorize VKMS is not ready. Recovery will check the installed service, module and topology before making changes."
        property bool rebootRequired: false
        objectName: "vkmsRecoveryPopup"
        modal: true
        focus: true
        closePolicy: Popup.CloseOnEscape
        anchors.centerIn: parent
        width: Math.min(440, root.width - 40)
        height: vkmsRecoveryContent.implicitHeight + 44
        padding: 22
        background: Rectangle {
            color: theme.surface
            border.color: theme.border
            border.width: 1
            radius: theme.cardRadius
        }
        Overlay.modal: Rectangle { color: "#99000000" }

        ColumnLayout {
            id: vkmsRecoveryContent
            anchors.fill: parent
            spacing: 14

            Text {
                text: "Recover Monitorize VKMS"
                color: theme.textPrimary
                font.pixelSize: 18
                font.weight: Font.Bold
                Layout.fillWidth: true
            }
            TextArea {
                readOnly: true
                selectByMouse: true
                background: null
                text: vkmsRecoveryPopup.message
                color: theme.textSecondary
                font.pixelSize: 12
                wrapMode: TextEdit.Wrap
                Layout.fillWidth: true
            }
            GridLayout {
                columns: root.compact ? 1 : 3
                Layout.alignment: Qt.AlignRight
                columnSpacing: 10
                rowSpacing: 10
                CustomButton {
                    text: "Restart system…"
                    visible: vkmsRecoveryPopup.rebootRequired
                    onClicked: backend.requestSystemRestart()
                }
                CustomButton {
                    text: "Recover host"
                    primary: false
                    enabled: !backend.remoteLoginSetupBusy
                    onClicked: backend.recoverVkmsHost()
                }
                CustomButton {
                    text: "Close"
                    onClicked: vkmsRecoveryPopup.close()
                }
            }
        }
    }

    Popup {
        id: updateToast
        objectName: "updateToast"
        property string product: ""
        property string version: ""
        readonly property bool vkms: product === "vkms"
        parent: Overlay.overlay
        x: (parent.width - width) / 2
        y: parent.height - height - 28
        z: 1001
        width: Math.min(480, parent.width - 32)
        padding: 12
        modal: false
        closePolicy: Popup.CloseOnEscape
        background: Rectangle {
            color: theme.surface
            border.color: theme.border
            radius: theme.controlRadius
        }
        contentItem: ColumnLayout {
            Text {
                text: updateToast.vkms ? "Monitorize VKMS update available"
                    : "Monitorize " + updateToast.version + " is available"
                color: theme.headingText
                font.bold: true
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            Text {
                visible: updateToast.vkms
                text: "Settings → Monitorize VKMS → Update"
                color: theme.textSecondary
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            RowLayout {
                CustomButton {
                    objectName: "updateToastAction"
                    text: updateToast.vkms ? "Open VKMS Settings" : "View release"
                    onClicked: {
                        if (!updateToast.vkms) {
                            Qt.openUrlExternally(backend.projectUpdateStatus.url)
                            updateToast.close()
                            return
                        }
                        updateToast.close()
                        root.vkmsSettingsRequested = true
                        root.navigate("SettingsPage.qml")
                        root.showRequestedVkmsSettings()
                    }
                }
                CustomButton {
                    text: "Dismiss"
                    primary: false
                    onClicked: updateToast.close()
                }
            }
        }
        onOpened: {
            backend.markUpdateNoticeShown(updateToast.product, updateToast.version)
            updateToastTimer.restart()
        }
        onClosed: {
            updateToastTimer.stop()
            Qt.callLater(root.showNextUpdateNotice)
        }
        Timer {
            id: updateToastTimer
            interval: 15000
            onTriggered: updateToast.close()
        }
    }

    Popup {
        id: stagnantCleanupToast
        parent: Overlay.overlay
        x: (parent.width - width) / 2
        y: parent.height - height - 28
        z: 1000
        width: Math.min(520, parent.width - 32)
        height: Math.max(48, contentItem.implicitHeight + topPadding + bottomPadding)
        modal: false
        focus: false
        padding: 12
        closePolicy: Popup.NoAutoClose
        background: Rectangle {
            color: root.stagnantCleanupSucceeded ? "#15803d" : "#b91c1c"
            radius: theme.controlRadius
        }
        contentItem: Text {
            text: root.stagnantCleanupMessage
            color: "white"
            wrapMode: Text.Wrap
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        onOpened: stagnantCleanupToastTimer.restart()
        Timer {
            id: stagnantCleanupToastTimer
            interval: 5000
            onTriggered: stagnantCleanupToast.close()
        }
    }

    Popup {
        id: restoreTokenClearToast
        parent: Overlay.overlay
        x: (parent.width - width) / 2
        y: parent.height - height - 28
        z: 1000
        width: Math.min(520, parent.width - 32)
        height: Math.max(48, contentItem.implicitHeight + topPadding + bottomPadding)
        modal: false
        focus: false
        padding: 12
        closePolicy: Popup.NoAutoClose
        background: Rectangle {
            color: root.restoreTokenClearSucceeded ? "#15803d" : "#b91c1c"
            radius: theme.controlRadius
        }
        contentItem: Text {
            text: root.restoreTokenClearMessage
            color: "white"
            wrapMode: Text.Wrap
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        onOpened: restoreTokenClearToastTimer.restart()
        Timer {
            id: restoreTokenClearToastTimer
            interval: 5000
            onTriggered: restoreTokenClearToast.close()
        }
    }

    Popup {
        id: firstRunSetupPopup
        modal: true
        focus: true
        closePolicy: Popup.NoAutoClose
        anchors.centerIn: parent
        width: Math.min(560, root.width - 40)
        height: Math.min(620, root.height - 40)
        padding: 24
        background: Rectangle {
            color: theme.background
            border.color: theme.border
            border.width: 1
            radius: theme.cardRadius
        }
        Overlay.modal: Rectangle { color: "#80000000" }

        Loader {
            id: firstRunSetupLoader
            anchors.fill: parent
            source: "SystemSetupPage.qml"
            active: firstRunSetupPopup.visible
            onLoaded: item.firstRun = true
        }

        Connections {
            target: firstRunSetupLoader.item
            ignoreUnknownSignals: true
            function onConfigurationSaved() {
                if (firstRunSetupLoader.item && firstRunSetupLoader.item.logoutRequired) {
                    setupActivationDialog.open()
                }
            }
            function onSetupCompleted() { firstRunSetupPopup.close() }
            function onCancellationRequested() { firstRunCancelPopup.open() }
        }
    }

    Dialog {
        id: setupActivationDialog
        objectName: "setupActivationDialog"
        anchors.centerIn: parent
        modal: true
        closePolicy: Popup.NoAutoClose
        title: "Setup complete"
        width: Math.min(480, root.width - 40)
        padding: 24
        header: null
        footer: null
        background: Rectangle {
            color: theme.surface
            border.color: theme.border
            radius: theme.cardRadius
        }
        contentItem: ColumnLayout {
            spacing: 18
            Text {
                text: setupActivationDialog.title
                color: theme.headingText
                font.pixelSize: 18
                font.weight: Font.DemiBold
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            Text {
                text: "Log out and back in, or restart your computer, to activate the changes."
                color: theme.textPrimary
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            CustomButton {
                objectName: "setupCompleteOkButton"
                text: "OK"
                Layout.alignment: Qt.AlignRight
                onClicked: backend.finishSystemSetup()
            }
        }
    }

    Popup {
        id: firstRunCancelPopup
        modal: true
        focus: true
        closePolicy: Popup.NoAutoClose
        anchors.centerIn: parent
        width: Math.min(380, root.width - 32)
        height: firstRunCancelContent.implicitHeight + 44
        padding: 22
        background: Rectangle {
            color: theme.surface
            border.color: theme.border
            border.width: 1
            radius: theme.cardRadius
        }
        Overlay.modal: Rectangle { color: "#99000000" }

        ColumnLayout {
            id: firstRunCancelContent
            anchors.fill: parent
            spacing: 14

            Text {
                text: "Skip system setup?"
                color: theme.textPrimary
                font.pixelSize: 18
                font.weight: Font.Bold
                Layout.fillWidth: true
            }

            Text {
                text: "Touch input or Moonlight connections may not work until you complete setup."
                color: theme.textSecondary
                font.pixelSize: 12
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }

            GridLayout {
                columns: root.compact ? 1 : 3
                Layout.alignment: Qt.AlignRight
                columnSpacing: 10
                rowSpacing: 10

                CustomButton {
                    text: "Finish setup"
                    primary: false
                    onClicked: firstRunCancelPopup.close()
                }

                CustomButton {
                    text: "I know what I’m doing"
                    onClicked: {
                        backend.markSystemSetupDecided()
                        firstRunCancelPopup.close()
                        firstRunSetupPopup.close()
                    }
                }
            }
        }
    }

    Button {
        id: backButton
        objectName: "globalBackButton"
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.topMargin: 14
        anchors.leftMargin: root.contentLeft
        z: 2
        visible: root.showGlobalBack
        text: "‹ Back"
        onClicked: stack.pop()
        background: Rectangle {
            implicitWidth: 82
            implicitHeight: 34
            color: parent.down ? theme.surfaceAlt : (parent.hovered ? theme.borderHover : theme.surface)
            border.color: theme.border
            radius: theme.controlRadius
            Behavior on color { ColorAnimation { duration: 150 } }
        }
        contentItem: Text {
            text: parent.text
            color: theme.cardTextPrimary
            font.pixelSize: 12
            font.weight: Font.Bold
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

}
