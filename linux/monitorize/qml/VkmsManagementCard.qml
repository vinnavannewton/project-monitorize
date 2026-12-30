import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

SectionCard {
    id: card
    objectName: "vkmsManagementCard"
    collapsible: false
    title: "Monitorize VKMS"
    symbol: "display"
    property var status: backend.vkmsManagementStatus
    property bool detailsExpanded: false
    property var authStatus: ({})
    property string authMessage: ""

    function requestAuthRefresh() {
        if (card.status && card.status.installed === true && typeof backend.refreshVkmsAuthorization === "function") {
            backend.refreshVkmsAuthorization()
        }
    }

    Component.onCompleted: requestAuthRefresh()
    onStatusChanged: {
        if (card.status && card.status.installed === true && authStatus.success === undefined) {
            requestAuthRefresh()
        }
    }

    Connections {
        target: backend
        ignoreUnknownSignals: true
        function onVkmsAuthorizationReady(result) {
            card.authStatus = result || ({})
        }
        function onVkmsAuthorizationChanged(result) {
            card.authMessage = (result && result.message) ? result.message : ""
        }
    }
    VkmsInstallNotice {
        Layout.fillWidth: true
        visible: card.status.installed === false && !card.status.checking
        description: "Required for start at boot virtual displays and creating virtual displays on Niri and Cinnamon (X11)."
        onInstallRequested: backend.openMonitorizeVkmsInstallPage()
    }
    ColumnLayout {
        Layout.fillWidth: true
        visible: card.status.installed !== false || card.status.checking
        spacing: 12
        Text {
            objectName: "vkmsHealthMessage"
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: !card.status.busy && card.status.completion_message ? card.status.completion_message
                : card.status.checking ? "Verifying installation…"
                : card.status.busy ? card.status.operation_message
                : (card.status.message || "Checking…")
            color: card.status.busy || card.status.checking ? theme.textPrimary
                : card.status.state === "working" || card.status.state === "restart_required" ? theme.successText : theme.textPrimary
        }
        UpdateVersionLabel {
            Layout.fillWidth: true
            status: backend.vkmsUpdateStatus.installed ? backend.vkmsUpdateStatus : ({installed: card.status.version})
        }
        Text {
            visible: card.status.up_to_date && !card.status.busy && !card.status.completion_message
            objectName: "vkmsCurrentNotice"
            text: "Already up to date"
            font.pixelSize: 12
            color: theme.successText
        }
        SelectableMessage {
            objectName: "vkmsKernelWarning"
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            visible: !card.status.busy && (card.status.unprepared_kernel_warning || "").length > 0
            text: card.status.unprepared_kernel_warning || ""
            color: theme.warningText
        }
        SelectableMessage {
            objectName: "vkmsHeaderNotice"
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            visible: !card.status.busy && (card.status.missing_headers_notice || "").length > 0
            text: card.status.missing_headers_notice || ""
            color: theme.warningText
        }
        SelectableMessage {
            objectName: "vkmsSecureBootNotice"
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            visible: !card.status.busy && (card.status.secure_boot_notice || "").length > 0
            text: card.status.secure_boot_notice || ""
            color: theme.warningText
        }
        SelectableMessage {
            objectName: "vkmsPackageManagedNotice"
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            visible: card.status.installed === true && card.status.package_managed === true
            text: card.status.package_managed_notice || "Managed by your system package manager. Use your distribution's package manager to update or reinstall Monitorize VKMS."
            color: theme.textSecondary
        }
        Flow {
            spacing: 8
            visible: card.status.installed === true
            Layout.fillWidth: true
            CustomButton {
                objectName: "vkmsReinstallButton"
                width: implicitWidth
                height: implicitHeight
                visible: card.status.package_managed !== true
                text: "Reinstall"; primary: false
                enabled: !card.status.checking && !card.status.busy && !backend.systemSetupRunning
                    && !backend.remoteLoginSetupBusy && !backend.applyingConfiguration
                onClicked: {
                    card.detailsExpanded = true
                    backend.reinstallMonitorizeVkms()
                }
            }
            CustomButton {
                objectName: "vkmsUpdateButton"
                width: implicitWidth
                height: implicitHeight
                visible: card.status.package_managed !== true
                text: "Update"
                enabled: !card.status.checking && !card.status.busy && !backend.systemSetupRunning
                    && !backend.remoteLoginSetupBusy && !backend.applyingConfiguration
                onClicked: {
                    card.detailsExpanded = true
                    backend.updateMonitorizeVkms()
                }
            }
            CustomButton {
                objectName: "vkmsDetailsButton"
                width: implicitWidth
                height: implicitHeight
                text: card.detailsExpanded ? "Hide details" : "Show details"
                primary: false
                onClicked: card.detailsExpanded = !card.detailsExpanded
            }
        }
        ColumnLayout {
            objectName: "vkmsAuthorizationSection"
            Layout.fillWidth: true
            visible: card.status.installed === true
            spacing: 8
            Text {
                objectName: "vkmsAuthStatusText"
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                text: card.authStatus.host_update_required
                    ? "Passwordless Display Creation: update monitorize-vkms required"
                    : card.authStatus.success === true && card.authStatus.unattended_enabled === true
                    ? "Passwordless Display Creation: Enabled"
                    : card.authStatus.success === true && card.authStatus.unattended_enabled === false
                    ? "Passwordless Display Creation: Disabled"
                    : card.authStatus.success === false
                    ? "Passwordless Display Creation: Unavailable"
                    : "Passwordless Display Creation: Checking…"
                color: card.authStatus.success === true && card.authStatus.unattended_enabled === true
                    ? theme.successText : theme.textPrimary
            }
            Flow {
                spacing: 8
                Layout.fillWidth: true
                CustomButton {
                    objectName: "vkmsAuthToggleButton"
                    width: implicitWidth
                    height: implicitHeight
                    text: card.authStatus.unattended_enabled === true ? "Disable" : "Enable"
                    primary: card.authStatus.unattended_enabled !== true
                    enabled: !card.status.checking && !card.status.busy && !backend.systemSetupRunning
                        && !backend.remoteLoginSetupBusy && !backend.applyingConfiguration
                        && !card.authStatus.host_update_required
                    onClicked: {
                        card.authMessage = ""
                        if (typeof backend.setVkmsUnattended === "function") {
                            backend.setVkmsUnattended(card.authStatus.unattended_enabled !== true)
                        }
                    }
                }
                CustomButton {
                    objectName: "vkmsAuthReauthorizeButton"
                    width: implicitWidth
                    height: implicitHeight
                    visible: card.authStatus.unattended_enabled === true
                    text: "Reauthorize"
                    primary: false
                    enabled: !card.status.checking && !card.status.busy && !backend.systemSetupRunning
                        && !backend.remoteLoginSetupBusy && !backend.applyingConfiguration
                    onClicked: {
                        card.authMessage = ""
                        if (typeof backend.setVkmsUnattended === "function") {
                            backend.setVkmsUnattended(true)
                        }
                    }
                }
            }
            SelectableMessage {
                objectName: "vkmsAuthMessage"
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                text: card.authMessage || (card.authStatus.success === false && card.authStatus.message ? card.authStatus.message : "")
                visible: text.length > 0
                color: theme.textSecondary
            }
        }
        SelectableMessage {
            objectName: "vkmsOperationMessage"
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: card.status.busy ? "" : (card.status.operation_message || "")
            visible: text.length > 0
            color: theme.textSecondary
        }
        ScrollView {
            id: detailsScroll
            Layout.fillWidth: true
            Layout.preferredHeight: 180
            visible: card.detailsExpanded
            clip: true
            contentWidth: availableWidth
            onVisibleChanged: if (visible) Qt.callLater(logFlick.scrollToLatest)
            Flickable {
                id: logFlick
                objectName: "vkmsLogViewport"
                clip: true
                boundsBehavior: Flickable.StopAtBounds
                contentWidth: width
                contentHeight: logText.height
                function scrollToLatest() {
                    if (!detailsScroll.visible) return
                    logText.cursorPosition = logText.length
                    contentY = Math.max(originY, originY + contentHeight - height)
                }
                onContentHeightChanged: Qt.callLater(scrollToLatest)
                onHeightChanged: Qt.callLater(scrollToLatest)
                TextArea.flickable: TextArea {
                    id: logText
                    objectName: "vkmsLogText"
                    text: (card.status.details || "") + ((card.status.logs || "").length > 0 ? "\n" + card.status.logs : "")
                    onTextChanged: Qt.callLater(logFlick.scrollToLatest)
                    placeholderText: "No VKMS log output yet."
                    placeholderTextColor: theme.textSecondary
                    font.family: "monospace"
                    readOnly: true; selectByMouse: true
                    textFormat: TextEdit.PlainText
                    wrapMode: TextEdit.Wrap
                    color: theme.textSecondary
                    background: Rectangle { color: theme.logBoxBackground; radius: theme.controlRadius }
                }
            }
        }
    }
}
