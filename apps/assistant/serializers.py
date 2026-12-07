from rest_framework import serializers

from .service import MAX_CHARS, MAX_HISTORY


class HistoryMessageSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=("user", "assistant"))
    content = serializers.CharField(max_length=MAX_CHARS, allow_blank=True, trim_whitespace=False)


class ChatRequestSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=MAX_CHARS)
    history = HistoryMessageSerializer(many=True, required=False, max_length=MAX_HISTORY)


class ChatResponseSerializer(serializers.Serializer):
    reply = serializers.CharField()
    tools_used = serializers.ListField(child=serializers.CharField())


class StatusResponseSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    suggestions = serializers.ListField(child=serializers.CharField())
