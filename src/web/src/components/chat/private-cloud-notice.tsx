// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { ShieldAlert } from "lucide-react"
import { Button } from "@/components/ui/button"
import type { CloudSendChoice, CloudSendNotice } from "@/hooks/use-chat-send"

interface PrivateCloudNoticeProps {
  notice: CloudSendNotice
  onChoose: (choice: CloudSendChoice) => void
}

/** Shown in Private Mode before a message goes to a cloud model. */
export function PrivateCloudNotice({ notice, onChoose }: PrivateCloudNoticeProps) {
  const { provider, model, localModel } = notice
  return (
    <div role="alertdialog" aria-label="Private Mode cloud send" className="flex flex-wrap items-center gap-2 border-t bg-amber-500/10 px-4 py-2 text-xs">
      <ShieldAlert className="h-4 w-4 shrink-0 text-amber-500" />
      <span className="flex-1">
        Private Mode is on, but {model} runs in the cloud: this message would be sent to {provider}.
        {localModel ? ` A local model (${localModel.replace(/^[a-z]+\//, "")}) is available instead.` : ""}
      </span>
      {localModel && (
        <Button size="sm" className="h-6 text-xs" onClick={() => onChoose("local")}>
          Use local model
        </Button>
      )}
      <Button size="sm" variant={localModel ? "ghost" : "default"} className="h-6 text-xs" onClick={() => onChoose("cloud")}>
        Send to {provider}
      </Button>
      <Button size="sm" variant="ghost" className="h-6 text-xs" onClick={() => onChoose("cancel")}>
        Cancel
      </Button>
    </div>
  )
}
