from rest_framework import status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core.permissions import IsTenantMember

from . import service
from .serializers import ChatRequestSerializer, ChatResponseSerializer, StatusResponseSerializer
from .tools import AssistantContext


class AssistantStatusView(APIView):
    """Whether the assistant is available, plus role-aware starter questions."""

    permission_classes = [IsTenantMember]
    serializer_class = StatusResponseSerializer

    def get(self, request):
        return Response(
            {
                "enabled": service.assistant_enabled(),
                "suggestions": service.suggestions_for(request.membership.role),
            }
        )


class AssistantChatView(APIView):
    """One conversational turn. The client sends the prior turns; nothing is stored."""

    permission_classes = [IsTenantMember]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "assistant"
    serializer_class = ChatResponseSerializer

    def post(self, request):
        ser = ChatRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ctx = AssistantContext(request=request)
        try:
            result = service.run_chat(
                ctx, ser.validated_data["message"], ser.validated_data.get("history") or []
            )
        except service.AssistantUnavailable as e:
            return Response({"detail": e.detail, "code": "assistant_unavailable"}, status=e.status)
        return Response({"reply": result.reply, "tools_used": result.tools_used}, status=status.HTTP_200_OK)
