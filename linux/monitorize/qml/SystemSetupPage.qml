import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Item {
    id: page
    objectName: "systemSetupPage"
    property bool setupAvailable: false
    property bool applying: false
    property bool helperBusy: false
    property bool helperInterrupted: false
    property bool statusSucceeded: false
    property bool statusFailed: false
    property bool submittedInPage: false
    property string statusMessage: ""
    property bool firstRun: false
    property bool inputReady: false
    property string inputStateMessage: ""
    property bool isFlatpak: false
    property bool kmsBridgeReady: false
    property string kmsBridgeMessage: ""
    property bool completionSent: false
    signal configurationSaved()
    property bool inputLogoutRequired: false
    property bool kmsBridgeLogoutRequired: false
    readonly property bool logoutRequired: inputLogoutRequired || kmsBridgeLogoutRequired
    property var completedActions: ({})
    property bool inputRequested: true
    property bool firewallRequested: true
    property bool kmsBridgeRequested: false
    property var firewallScope: ({checking: true, zones: []})
    property var selectedZones: []
    property bool scopeLoaded: false
    property bool scopeInitialized: false
    property bool waitingForScope: false
    property bool progressPending: false
    property int setupActions: 0
    property int finishedActions: 0
    property bool hostStarted: false
    property string runningAction: ""
    readonly property bool showProgress: applying || helperBusy || waitingForScope
    signal setupCompleted()
    signal cancellationRequested()

    property int statusTicket: 0
    property var pendingResult: null

    function refreshStatus() {
        if (typeof backend.requestSystemSetupStatus === "function") {
            if (!page.statusTicket) page.statusTicket = backend.requestSystemSetupStatus()
            return
        }
        receiveStatus(backend.getSystemSetupStatus())
    }

    function receiveStatus(status) {
        setupAvailable = status["available"] === true
        page.helperBusy = status["busy"] === true
        page.helperInterrupted = status["interrupted"] === true
        page.statusSucceeded = false
        page.statusFailed = !setupAvailable || page.helperInterrupted || (status["request_succeeded"] === false && !!status["result_message"])
        page.completedActions = status["completed_actions"] || ({})
        page.inputLogoutRequired = status["logout_required"] === true
        page.inputReady = status["input_ready"] === true
        page.inputStateMessage = status["input_message"] || "Input has not been configured."
        page.isFlatpak = status["is_flatpak"] === true
        page.kmsBridgeReady = status["kms_bridge_ready"] === true
        page.kmsBridgeLogoutRequired = page.isFlatpak && status["kms_bridge_code"] === "logout_required"
        page.kmsBridgeMessage = status["kms_bridge_message"] || "Installs the small host KMS helper so zero-copy KMS capture works inside Flatpak."
        page.inputRequested = !page.completedActions["input"] || (!status["input_ready"] && !page.inputLogoutRequired)
        page.firewallRequested = !page.completedActions["firewall"] || status["firewall_scope_current"] === false
        if (!page.isFlatpak || page.kmsBridgeLogoutRequired) page.kmsBridgeRequested = false
        if (!setupAvailable) page.statusMessage = status["message"] || "System setup prerequisites need repair."
        else if (page.helperBusy) page.statusMessage = "System setup is still running. Waiting for its verified result…"
        else if (status["interrupted"]) page.statusMessage = status["message"] || "Previous setup was interrupted. Completed steps were recovered; retry verifies any unfinished steps."
        else if (page.inputLogoutRequired) page.statusMessage = page.inputStateMessage
        else if (page.kmsBridgeLogoutRequired) page.statusMessage = page.kmsBridgeMessage
        else if (status["result_message"]) page.statusMessage = status["result_message"]
        let selected = status["selected_actions"] || []
        let inputSelected = selected.indexOf("input") !== -1
        let kmsBridgeSelected = selected.indexOf("kms_bridge") !== -1
        let firstRunSelection = inputSelected || selected.indexOf("firewall") !== -1 || kmsBridgeSelected
        let kmsBridgeUnverified = kmsBridgeSelected && !page.kmsBridgeReady && !page.kmsBridgeLogoutRequired
        if (page.isFlatpak && kmsBridgeUnverified) page.kmsBridgeRequested = true
        if ((page.firstRun || page.submittedInPage) && setupAvailable && !page.helperBusy && !status["interrupted"] &&
                status["request_succeeded"] && firstRunSelection && !kmsBridgeUnverified &&
                (!inputSelected || status["input_ready"] || page.inputLogoutRequired)) {
            if (selected.indexOf("firewall") !== -1 && typeof backend.refreshFirewallScope === "function") {
                page.waitingForScope = true
                backend.refreshFirewallScope()
            } else page.statusSucceeded = true
        }
        if (!page.helperBusy && !page.helperInterrupted && status["firewall_scope_current"] === false && status["firewall_scope_message"] &&
                !(status["firewall_scope_polkit_restricted"] === true && !page.completedActions["firewall"]))
            page.statusMessage = status["firewall_scope_message"]
        if (!page.helperBusy && !page.helperInterrupted && status["request_succeeded"] && kmsBridgeUnverified) {
            page.statusFailed = true
            page.statusMessage = page.kmsBridgeMessage
        }
    }

    function receiveScope(scope) {
        let available = (scope["zones"] || []).map(function(zone) { return zone.name })
        let choices = selectedZones.filter(function(name) { return available.indexOf(name) !== -1 })
        if (!scopeInitialized && available.length === 1) choices = available.slice()
        selectedZones = choices
        scopeLoaded = true
        if (scope["available"] === true) scopeInitialized = true
        firewallScope = scope
        if (scope["available"] === false && scope["polkit_restricted"] !== true && !applying && !waitingForScope)
            firewallRequested = false
        if (waitingForScope) {
            waitingForScope = false
            statusSucceeded = scope["scope_current"] === true ||
                (scope["available"] === false && scope["needs_attention"] === false)
            if (!statusSucceeded) {
                page.firewallRequested = true
                statusMessage = scope["message"] || "Firewall access could not be verified. Review network selection and retry."
            }
        } else if (!page.helperBusy && !page.helperInterrupted && scope["scope_current"] === false && completedActions["firewall"]) {
            statusSucceeded = false
            page.firewallRequested = true
            statusMessage = scope["message"] || "Review firewall network access."
        }
    }
    Component.onCompleted: {
        refreshStatus()
        if (!page.statusTicket && typeof backend.refreshFirewallScope === "function") backend.refreshFirewallScope()
    }
    Timer {
        interval: 1000
        repeat: true
        running: page.helperBusy && !page.applying
        onTriggered: page.refreshStatus()
    }
    Timer {
        interval: 500
        repeat: true
        running: (page.applying || page.helperBusy) && typeof backend.refreshSystemSetupProgress === "function"
        onTriggered: {
            if (!page.progressPending) {
                page.progressPending = true
                backend.refreshSystemSetupProgress()
            }
        }
    }
    Connections {
        target: backend
        ignoreUnknownSignals: true
        function onFirewallScopeReady(scope) { page.receiveScope(scope) }
        function onSystemSetupProgressReady(progress) {
            page.progressPending = false
            if ((!page.applying && !page.helperBusy) || !progress["total"]) return
            page.hostStarted = true
            page.setupActions = progress["total"]
            page.finishedActions = progress["finished"]
            page.runningAction = progress["current"]
        }
        function onSystemSetupFinished(result) {
            if (!page.applying) return
            if (typeof backend.requestSystemSetupStatus === "function") {
                page.pendingResult = result
                page.statusTicket = backend.requestSystemSetupStatus()
                return
            }
            page.finishWithStatus(result, backend.getSystemSetupStatus())
        }
        function onSystemSetupStatusReady(ticket, status) {
            if (ticket !== page.statusTicket) return
            page.statusTicket = 0
            if (page.pendingResult !== null) {
                let result = page.pendingResult
                page.pendingResult = null
                page.finishWithStatus(result, status)
            } else {
                page.receiveStatus(status)
                if (typeof backend.refreshFirewallScope === "function") backend.refreshFirewallScope()
            }
        }
    }

    function finishWithStatus(result, status) {
        page.applying = false
        page.submittedInPage = true
        page.helperInterrupted = false
        page.statusSucceeded = result["success"] === true
        page.statusFailed = !page.statusSucceeded
        let completed = Object.assign({}, page.completedActions)
        let actions = result["actions"] || ({})
        if (Object.keys(actions).length) {
            page.hostStarted = true
            page.finishedActions = Object.keys(actions).length
        }
        for (let name in actions) {
            if (actions[name]["success"] === true) completed[name] = actions[name]["message"] || "Completed"
        }
        page.completedActions = completed
        if (actions["input"] && actions["input"]["success"] === true) page.inputRequested = false
        if (actions["firewall"] && actions["firewall"]["success"] === true) page.firewallRequested = false
        if (actions["kms_bridge"] && actions["kms_bridge"]["success"] === true) page.kmsBridgeRequested = false
        page.inputLogoutRequired = status["logout_required"] === true
        page.inputReady = status["input_ready"] === true
        page.inputStateMessage = status["input_message"] || "Input has not been configured."
        page.isFlatpak = status["is_flatpak"] === true
        page.kmsBridgeReady = status["kms_bridge_ready"] === true
        page.kmsBridgeLogoutRequired = page.isFlatpak && status["kms_bridge_code"] === "logout_required"
        page.kmsBridgeMessage = status["kms_bridge_message"] || page.kmsBridgeMessage
        let kmsBridgeUnverified = actions["kms_bridge"] && actions["kms_bridge"]["success"] === true
            && !page.kmsBridgeReady && !page.kmsBridgeLogoutRequired
        if (kmsBridgeUnverified) {
            delete completed["kms_bridge"]
            page.completedActions = completed
            page.statusSucceeded = false
            page.statusFailed = true
            page.kmsBridgeRequested = true
        }
        if (actions["firewall"] && actions["firewall"]["success"] === true) {
            if (status["firewall_scope_checking"]) {
                page.waitingForScope = page.statusSucceeded
                page.statusSucceeded = false
            } else if (status["firewall_scope_current"] === false) {
                page.statusSucceeded = false
                page.firewallRequested = true
            }
        }
        if (actions["input"] && actions["input"]["success"] === true && !page.inputReady && !page.inputLogoutRequired) {
            page.statusSucceeded = false
            page.waitingForScope = false
            page.inputRequested = true
        }
        page.statusMessage = result["message"] || "System setup failed."
        if (Object.keys(actions).length) {
            let outcomes = []
            for (let name in actions) {
                if (name === "kms_bridge" && (kmsBridgeUnverified || page.kmsBridgeLogoutRequired))
                    outcomes.push(page.kmsBridgeMessage)
                else if (name === "input" && actions[name]["success"])
                    outcomes.push(page.inputStateMessage)
                else
                    outcomes.push(actions[name]["message"])
            }
            page.statusMessage = outcomes.join("\n")
        }
        if (completed["input"]) completed["input"] = page.inputStateMessage
        let summaries = []
        for (let name in completed) {
            if (page.statusMessage.indexOf(completed[name]) === -1) summaries.push(completed[name])
        }
        if (summaries.length) page.statusMessage = summaries.join("\n") + "\n" + page.statusMessage
        if (page.inputLogoutRequired && page.statusMessage.indexOf(page.inputStateMessage) === -1)
            page.statusMessage += "\nLog out and back in to enable input in this session."
        if (page.kmsBridgeLogoutRequired && page.statusMessage.indexOf(page.kmsBridgeMessage) === -1)
            page.statusMessage += "\n" + page.kmsBridgeMessage
    }

    function completeSetup() {
        if (!statusSucceeded || completionSent) return
        completionSent = true
        backend.markSystemSetupDecided()
        configurationSaved()
        setupCompleted()
    }
    ColumnLayout {
        anchors.fill: parent
        spacing: 16

    ScrollView {
        id: setupScroll
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        contentWidth: availableWidth
        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
        rightPadding: ScrollBar.vertical.visible ? 12 : 0
    ColumnLayout {
        width: setupScroll.availableWidth
        spacing: 16

        Text {
            text: "Finish system setup"
            color: theme.textPrimary
            font.pixelSize: 22
            font.weight: Font.DemiBold
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        Text {
            visible: !page.statusSucceeded
            text: "Choose the changes to authorize. You may be asked for your administrator password."
            color: theme.textSecondary
            font.pixelSize: 13
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        Rectangle {
            objectName: "systemSetupCompletedBanner"
            visible: page.statusSucceeded
            Layout.fillWidth: true
            implicitHeight: completionLabel.implicitHeight + 20
            radius: theme.controlRadius
            color: Qt.rgba(theme.successText.r, theme.successText.g, theme.successText.b, 0.12)
            border.color: theme.successText

            Text {
                id: completionLabel
                anchors.fill: parent
                anchors.margins: 10
                text: "✓  Setup completed"
                color: theme.successText
                font.pixelSize: 15
                font.weight: Font.DemiBold
                wrapMode: Text.WordWrap
            }
        }

        Rectangle {
            Layout.fillWidth: true
            implicitHeight: options.implicitHeight + 32
            enabled: !page.applying && !page.helperBusy && !page.waitingForScope && !page.statusSucceeded
            color: theme.surface
            border.color: theme.border
            radius: theme.cardRadius

            ColumnLayout {
                id: options
                anchors.fill: parent
                anchors.margins: 16
                spacing: 12

                CustomCheckBox {
                    id: inputCheck
                    objectName: "systemSetupInputCheck"
                    checked: page.statusSucceeded ? page.inputReady || page.inputLogoutRequired : page.inputRequested
                    keepCheckedBlue: page.statusSucceeded
                    text: page.statusSucceeded ? "Touch and input"
                                               : page.inputReady ? "Recheck input permissions" : "Enable touch and input"
                    onToggled: page.inputRequested = checked
                    Layout.fillWidth: true
                }


                Text {
                    text: page.inputStateMessage
                    font.bold: page.inputReady || page.inputLogoutRequired
                    color: theme.cardTextMuted
                    font.pixelSize: 11
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                    leftPadding: 24
                }

                CustomCheckBox {
                    id: firewallCheck
                    objectName: "systemSetupFirewallCheck"
                    checked: page.statusSucceeded ? !!page.completedActions["firewall"] : page.firewallRequested
                    keepCheckedBlue: page.statusSucceeded
                    text: page.statusSucceeded ? "Moonlight firewall access" : "Allow Moonlight through the firewall"
                    onToggled: page.firewallRequested = checked
                    Layout.fillWidth: true
                }

                Text {
                    visible: !page.statusSucceeded
                    text: "Choose the firewalld networks that may receive streaming and discovery traffic. UFW permissions apply to all networks. Network changes are checked automatically."
                    color: theme.cardTextMuted
                    font.pixelSize: 11
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                    leftPadding: 24
                }
                Text {
                    visible: firewallCheck.checked && typeof backend.refreshFirewallScope === "function" && !page.scopeLoaded
                    text: "Checking firewall networks…"
                    color: theme.cardTextMuted
                    Layout.fillWidth: true
                }
                Repeater {
                    model: !page.statusSucceeded && firewallCheck.checked && page.firewallScope["running"] ? page.firewallScope["zones"] : []
                    delegate: CustomCheckBox {
                        required property var modelData
                        objectName: "firewallZone_" + modelData.name
                        Layout.fillWidth: true
                        text: modelData.name + (modelData.interfaces.length ? " · " + modelData.interfaces.join(", ") : "") +
                              (modelData.sources.length ? " · " + modelData.sources.join(", ") : "") +
                              (modelData.default ? " (default network)" : "")
                        checked: page.selectedZones.indexOf(modelData.name) !== -1
                        onToggled: {
                            let choices = page.selectedZones.filter(function(name) { return name !== modelData.name })
                            if (checked) choices.push(modelData.name)
                            page.selectedZones = choices
                        }
                    }
                }
                Text {
                    objectName: "firewallScopeErrorText"
                    visible: !page.statusSucceeded && page.scopeLoaded && page.firewallScope["available"] === false
                    text: page.firewallScope["polkit_restricted"] === true
                          ? "System Polkit policy restricts reading firewall zones before approval. Active firewall zones will be detected and configured automatically after administrator approval."
                          : (page.firewallScope["message"] || "Could not inspect firewall networks.")
                    color: page.firewallScope["polkit_restricted"] === true ? theme.cardTextMuted : theme.errorText
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
                CustomButton {
                    visible: !page.statusSucceeded && firewallCheck.checked && page.scopeLoaded
                    text: "Refresh networks"
                    primary: false
                    onClicked: {
                        page.scopeLoaded = false
                        backend.refreshFirewallScope()
                    }
                }

                CustomCheckBox {
                    id: kmsBridgeCheck
                    objectName: "kmsBridgeCheck"
                    visible: page.isFlatpak
                    checked: page.statusSucceeded ? page.kmsBridgeReady || page.kmsBridgeLogoutRequired : page.kmsBridgeRequested
                    keepCheckedBlue: page.statusSucceeded
                    text: page.statusSucceeded ? "KMS capture bridge (optional)"
                                               : page.kmsBridgeReady ? "Reinstall KMS capture bridge (optional)" : "Enable KMS capture bridge (optional)"
                    onToggled: page.kmsBridgeRequested = checked
                    Layout.fillWidth: true
                }

                Text {
                    visible: page.isFlatpak
                    text: page.kmsBridgeMessage || "Installs the small host KMS helper so zero-copy KMS capture works inside Flatpak."
                    font.bold: page.kmsBridgeReady
                    color: theme.cardTextMuted
                    font.pixelSize: 11
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                    leftPadding: 24
                }
            }
        }

        Text {
            visible: !setupAvailable && !page.statusTicket
            text: "System setup needs Polkit and trusted Monitorize setup assets."
            color: theme.errorText
            font.pixelSize: 12
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        TextArea {
            readOnly: true
            selectByMouse: true
            background: null
            text: page.statusMessage
            textFormat: TextEdit.PlainText
            visible: statusMessage.length > 0
            color: page.statusFailed ? theme.errorText : theme.textSecondary
            font.pixelSize: 12
            wrapMode: TextEdit.Wrap
            Layout.fillWidth: true
        }

        CustomButton {
            text: "Log out…"
            visible: page.logoutRequired && !page.firstRun
            enabled: !page.applying && !page.helperBusy && !backend.remoteLoginSetupBusy
            onClicked: {
                if (page.statusSucceeded && page.firstRun) backend.markSystemSetupDecided()
                backend.requestSessionLogout()
            }
        }

        CustomButton {
            text: "Configure Wi-Fi before login…"
            visible: !page.firstRun
            primary: false
            enabled: !page.applying && !page.helperBusy
            onClicked: page.StackView.view.push("BootWifiSetupPage.qml")
        }
    }
    }

        Label {
            visible: page.showProgress && !page.statusSucceeded
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: page.waitingForScope ? "Verifying firewall access…" :
                  !page.hostStarted ? "Waiting for administrator approval…" :
                  page.runningAction === "input" ? "Configuring touch and input…" :
                  page.runningAction === "firewall" ? "Configuring firewall access…" :
                  page.runningAction === "kms_bridge" ? "Installing the KMS capture bridge…" :
                  "Applying system settings…"
        }

        ProgressBar {
            visible: page.showProgress
            from: 0
            to: page.setupActions + 2
            value: page.waitingForScope ? to - 1 :
                   page.hostStarted ? 1 + page.finishedActions : 0
            Layout.fillWidth: true
        }

        RowLayout {
            objectName: "systemSetupActions"
            Layout.fillWidth: true
            spacing: 10

            CustomButton {
                visible: !page.statusSucceeded
                text: page.firstRun ? "Cancel" : "Back"
                primary: false
                enabled: !page.applying && !page.helperBusy
                onClicked: {
                    if (page.firstRun) page.cancellationRequested()
                    else page.StackView.view.pop()
                }
            }

            CustomButton {
                objectName: "systemSetupAuthorizeButton"
                Layout.fillWidth: true
                visible: !page.statusSucceeded
                text: page.applying || page.helperBusy ? "Applying setup…" : page.waitingForScope ? "Verifying setup…" : "Authorize and finish setup"
                enabled: setupAvailable && !page.statusTicket && !helperBusy && !applying && !page.waitingForScope &&
                         (inputCheck.checked || firewallCheck.checked || (page.isFlatpak && kmsBridgeCheck.checked)) &&
                         (!firewallCheck.checked || typeof backend.refreshFirewallScope !== "function" ||
                          (page.scopeLoaded &&
                           (page.firewallScope["polkit_restricted"] === true ||
                            (page.firewallScope["available"] === true &&
                             (!page.firewallScope["running"] || page.selectedZones.length > 0)))))
                onClicked: {
                    page.setupActions = Number(inputCheck.checked) + Number(firewallCheck.checked)
                                        + Number(page.isFlatpak && kmsBridgeCheck.checked)
                    page.finishedActions = 0
                    page.hostStarted = false
                    page.runningAction = ""
                    page.submittedInPage = true
                    applying = true
                    if (typeof backend.startScopedSystemSetup === "function") {
                        if (page.isFlatpak)
                            backend.startScopedSystemSetup(inputCheck.checked, firewallCheck.checked, page.selectedZones, kmsBridgeCheck.checked)
                        else
                            backend.startScopedSystemSetup(inputCheck.checked, firewallCheck.checked, page.selectedZones)
                    } else backend.startSystemSetup(inputCheck.checked, firewallCheck.checked)
                }
            }
            CustomButton {
                objectName: "systemSetupDoneButton"
                text: "Done"
                visible: page.statusSucceeded
                onClicked: {
                    if (page.statusSucceeded && page.firstRun) {
                        page.completeSetup()
                    } else page.StackView.view.pop()
                }
            }
        }
    }
}
